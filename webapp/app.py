from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from adapters import ADAPTER_REGISTRY
from config import load_supplier_configs, save_supplier_configs
from .auth import authenticate_user, change_password, ensure_bootstrap_users
from .config import WebAppConfig, load_webapp_config
from .db import connect, init_db
from .ecs_jobs import count_ecs_stream_matches, read_ecs_task_logs
from .jobs import JobRunner, build_job_command, get_job, list_jobs, queue_job, tail_file, extract_worker_run_summary
from .service import (
    build_supplier_from_form,
    parse_bool_form,
    read_json_file,
    resolve_allowed_artifact,
    save_dashboard_secret,
    supplier_by_slug,
    supplier_health_summary,
    system_health,
    validate_ybm_token,
)


def template_context(request: Request, **extra: Any) -> dict[str, Any]:
    context = {"request": request, "current_user": request.session.get("user")}
    context.update(extra)
    return context


def require_user(request: Request) -> dict[str, str]:
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return user


def load_job_logs(job: dict[str, Any], app_config: WebAppConfig) -> tuple[str, str, str]:
    if job.get("backend") == "ecs_fargate" and job.get("remote_job_id"):
        try:
            log_group, log_stream, logs = read_ecs_task_logs(
                app_config.ecs_backend,
                task_arn=job["remote_job_id"],
                log_group=job.get("cloudwatch_log_group", "") or "",
                log_stream=job.get("cloudwatch_log_stream", "") or "",
            )
        except Exception as exc:  # pragma: no cover - defensive path for AWS hiccups
            fallback = f"Unable to load CloudWatch logs right now: {exc}"
            return (
                job.get("cloudwatch_log_group", "") or "",
                job.get("cloudwatch_log_stream", "") or "",
                fallback,
            )
        return log_group, log_stream, logs
    if not job.get("log_path"):
        return job.get("cloudwatch_log_group", "") or "", job.get("cloudwatch_log_stream", "") or "", ""
    return (
        job.get("cloudwatch_log_group", "") or "",
        job.get("cloudwatch_log_stream", "") or "",
        tail_file(Path(job["log_path"])),
    )


def count_local_log_matches(log_path: str | None, pattern: re.Pattern[str]) -> int:
    if not log_path:
        return 0
    path = Path(log_path)
    if not path.exists():
        return 0
    count = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if pattern.search(line):
                count += 1
    return count


PARSED_PRODUCT_RE = re.compile(r"\bParsed product\b")
ERROR_LINE_RE = re.compile(r"\b(ERROR|CRITICAL|Traceback|Exception|FAILED)\b", re.IGNORECASE)
PROGRESS_MARKER_RE = re.compile(r"\bPROGRESS\s+(?P<fields>.+)$")
PROGRESS_FIELD_RE = re.compile(r"\b(?P<key>phase|found|processed|scraped|uploaded|created|updated|failed|total|pages)=(?P<value>[^\s]+)")


def parse_live_progress(log_text: str) -> dict[str, int | str]:
    """Read the most recent absolute progress values emitted by an adapter."""
    progress: dict[str, int | str] = {
        "phase": "waiting",
        "found_count": 0,
        "processed_count": 0,
        "scraped_count": 0,
        "total_count": 0,
        "uploaded_count": 0,
        "created_count": 0,
        "updated_count": 0,
        "failed_count": 0,
    }
    for line in log_text.splitlines():
        marker = PROGRESS_MARKER_RE.search(line)
        if not marker:
            continue
        for field in PROGRESS_FIELD_RE.finditer(marker.group("fields")):
            key, value = field.group("key"), field.group("value")
            if key == "phase":
                progress["phase"] = value
            elif key == "found":
                progress["found_count"] = int(value)
            elif key == "processed":
                progress["processed_count"] = int(value)
            elif key == "scraped":
                progress["scraped_count"] = int(value)
            elif key in {"uploaded", "created", "updated", "failed"}:
                progress[f"{key}_count"] = int(value)
            elif key == "total":
                progress["total_count"] = int(value)
    return progress


def summarize_job_logs(log_text: str) -> str:
    if not log_text.strip():
        return "Scraped items: 0"

    lines = [line.rstrip() for line in log_text.splitlines() if line.strip()]
    scraped_items = sum(1 for line in lines if PARSED_PRODUCT_RE.search(line))
    error_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if "RESULT_RUN_SUMMARY" in line or not ERROR_LINE_RE.search(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        error_lines.append(line)

    summary_lines = [f"Scraped items: {scraped_items}"]
    if error_lines:
        summary_lines.append("")
        summary_lines.append("Potential errors:")
        summary_lines.extend(error_lines[-20:])
    return "\n".join(summary_lines)


def build_job_progress(
    job: dict[str, Any],
    app_config: WebAppConfig,
) -> dict[str, Any]:
    log_group, log_stream, log_tail = load_job_logs(job, app_config)
    live_progress = parse_live_progress(log_tail)
    summary = extract_worker_run_summary(log_tail)
    if not summary and not (job.get("backend") == "ecs_fargate" and job.get("remote_job_id")) and job.get("run_summary_path"):
        summary = read_json_file(Path(job["run_summary_path"]))
    if summary:
        sync = summary.get("sync_summary") or summary.get("stages", {}).get("sync", {})
        live_progress.update({"found_count": summary.get("discovered_product_url_count", 0),
                              "scraped_count": summary.get("product_count", 0),
                              "phase": "completed" if job.get("status") == "succeeded" else "finished"})
        for field in ("created", "updated", "failed"):
            live_progress[f"{field}_count"] = int(sync.get(f"{field}_products", 0))
        live_progress["uploaded_count"] = 0 if summary.get("dry_run") else int(sync.get("created_products", 0)) + int(sync.get("updated_products", 0))
    scraped_count = int(live_progress["scraped_count"])
    if not scraped_count and job.get("backend") == "ecs_fargate" and job.get("remote_job_id"):
        try:
            scraped_count = count_ecs_stream_matches(
                app_config.ecs_backend,
                task_arn=job["remote_job_id"],
                log_group=log_group,
                log_stream=log_stream,
            )
        except Exception:
            scraped_count = 0
    elif not scraped_count:
        scraped_count = count_local_log_matches(job.get("log_path"), PARSED_PRODUCT_RE)

    error_lines = []
    seen: set[str] = set()
    for line in log_tail.splitlines():
        if "RESULT_RUN_SUMMARY" in line or not ERROR_LINE_RE.search(line):
            continue
        if line in seen:
            continue
        seen.add(line)
        error_lines.append(line)

    if summary:
        sync = summary.get("sync_summary") or summary.get("stages", {}).get("sync", {})
        error_lines.extend(summary.get("validation", {}).get("errors", []))
        error_lines.extend(sync.get("errors", []))
        if sync.get("error"):
            error_lines.append(sync["error"])

    return {
        "run_summary": summary,
        "uploaded_count": live_progress["uploaded_count"],
        "created_count": live_progress["created_count"],
        "updated_count": live_progress["updated_count"],
        "failed_count": live_progress["failed_count"],
        "scraped_count": scraped_count,
        "found_count": live_progress["found_count"],
        "processed_count": live_progress["processed_count"],
        "total_count": live_progress["total_count"],
        "phase": live_progress["phase"],
        "errors": error_lines[-10:],
        "log_group": log_group,
        "log_stream": log_stream,
        "log_tail": log_tail,
    }


def create_app(config_path: Path | None = None) -> FastAPI:
    app_config = load_webapp_config(config_path)
    conn = connect(app_config.resolved_db_path())
    init_db(conn)
    ensure_bootstrap_users(conn, app_config)
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    supplier_config_path = app_config.resolved_supplier_config_path()
    job_runner = JobRunner(
        conn,
        app_config.resolved_env_path(),
        supplier_config_path,
        job_backend=app_config.job_backend,
        ecs_backend=app_config.ecs_backend,
        alert_email=app_config.alert_email,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        job_runner.start()
        job_runner.start_scheduler(
            enabled=app_config.scheduler_enabled,
            mode=app_config.scheduler_mode,
        )
        try:
            yield
        finally:
            job_runner.stop()
            conn.close()

    middleware = [
        Middleware(
            ProxyHeadersMiddleware,
            trusted_hosts=app_config.forwarded_allow_ips,
        ),
        Middleware(
            SessionMiddleware,
            secret_key=app_config.session_secret(),
            same_site=app_config.session_same_site,
            https_only=app_config.session_https_only,
        ),
    ]
    app = FastAPI(title="Supplier Control Panel", lifespan=lifespan, middleware=middleware)
    app.mount(
        "/static",
        StaticFiles(directory=str(Path(__file__).parent / "static")),
        name="static",
    )
    app.state.db = conn
    app.state.webapp_config = app_config
    app.state.job_runner = job_runner

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> HTMLResponse:
        user = request.session.get("user")
        if not user:
            return RedirectResponse("/login", status_code=302)
        suppliers = supplier_health_summary(conn, app_config)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            template_context(
                request,
                suppliers=suppliers,
                available_adapters=sorted(ADAPTER_REGISTRY.keys()),
            ),
        )

    @app.get("/connections", response_class=HTMLResponse)
    def connections_page(
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        suppliers = supplier_health_summary(conn, app_config)
        return templates.TemplateResponse(
            request,
            "connections.html",
            template_context(request, suppliers=suppliers),
        )

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        if request.session.get("user"):
            return RedirectResponse("/", status_code=302)
        return templates.TemplateResponse(
            request,
            "login.html",
            template_context(request, error=""),
        )

    @app.post("/login", response_class=HTMLResponse)
    def login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
    ) -> HTMLResponse:
        user = authenticate_user(conn, username, password)
        if user is None:
            return templates.TemplateResponse(
                request,
                "login.html",
                template_context(request, error="Invalid username or password."),
                status_code=401,
            )
        request.session["user"] = user
        return RedirectResponse("/", status_code=302)

    @app.post("/logout")
    def logout(request: Request, _: dict[str, str] = Depends(require_user)) -> RedirectResponse:
        request.session.clear()
        return RedirectResponse("/login", status_code=302)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "settings.html",
            template_context(
                request,
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            ),
        )

    @app.post("/settings/password")
    def update_password(
        request: Request,
        current_password: str = Form(...),
        new_password: str = Form(...),
        confirm_password: str = Form(...),
    ) -> RedirectResponse:
        user = require_user(request)
        if new_password != confirm_password:
            return RedirectResponse(
                "/settings?error=New+password+confirmation+does+not+match.",
                status_code=302,
            )
        error = change_password(
            conn,
            username=user["username"],
            current_password=current_password,
            new_password=new_password,
        )
        if error:
            return RedirectResponse(f"/settings?error={error.replace(' ', '+')}", status_code=302)
        return RedirectResponse(
            "/settings?notice=Password+updated+successfully.",
            status_code=302,
        )

    @app.get("/suppliers/new", response_class=HTMLResponse)
    def supplier_new_page(
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "supplier_form.html",
            template_context(
                request,
                title="Add Supplier",
                supplier=None,
                form_mode="create",
                available_adapters=sorted(ADAPTER_REGISTRY.keys()),
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            ),
        )

    @app.get("/suppliers/archived", response_class=HTMLResponse)
    def archived_suppliers_page(
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        suppliers = [
            summary
            for summary in supplier_health_summary(conn, app_config, include_archived=True)
            if summary["archived"]
        ]
        return templates.TemplateResponse(
            request,
            "archived_suppliers.html",
            template_context(request, suppliers=suppliers),
        )

    @app.get("/suppliers/{supplier_slug}", response_class=HTMLResponse)
    def supplier_detail(
        supplier_slug: str,
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        supplier = supplier_by_slug(supplier_slug, app_config)
        summaries = supplier_health_summary(conn, app_config, include_archived=True)
        selected = next(
            (summary for summary in summaries if summary["supplier_slug"] == supplier_slug),
            None,
        )
        if selected is None:
            raise HTTPException(status_code=404, detail="Supplier not found.")
        jobs = list_jobs(conn, supplier_slug=supplier_slug, limit=10)
        return templates.TemplateResponse(
            request,
            "supplier_detail.html",
            template_context(
                request,
                supplier=supplier,
                summary=selected,
                jobs=jobs,
                notice=request.query_params.get("notice", ""),
            ),
        )

    @app.get("/suppliers/{supplier_slug}/edit", response_class=HTMLResponse)
    def supplier_edit_page(
        supplier_slug: str,
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        supplier = supplier_by_slug(supplier_slug, app_config)
        return templates.TemplateResponse(
            request,
            "supplier_form.html",
            template_context(
                request,
                title=f"Edit {supplier_slug}",
                supplier=supplier,
                form_mode="edit",
                available_adapters=sorted(ADAPTER_REGISTRY.keys()),
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            ),
        )

    def _save_supplier_and_reload_scheduler(
        updated_supplier: dict[str, Any],
        *,
        create: bool,
        ybm_token_value: str = "",
    ) -> None:
        configs = load_supplier_configs(supplier_config_path)
        if create:
            if any(config.supplier_slug == updated_supplier["supplier_slug"] for config in configs):
                raise ValueError("Supplier slug already exists.")
            configs.append(build_supplier_from_form(**updated_supplier))
        else:
            replaced = False
            new_configs = []
            for config in configs:
                if config.supplier_slug == updated_supplier["supplier_slug"]:
                    new_configs.append(
                        build_supplier_from_form(
                            **updated_supplier,
                            existing_scrape_settings=config.scrape_settings,
                            existing_alert_settings=config.alert_settings,
                        )
                    )
                    replaced = True
                else:
                    new_configs.append(config)
            if not replaced:
                raise KeyError("Supplier not found.")
            configs = new_configs
        if ybm_token_value.strip():
            _category_count = validate_ybm_token(
                updated_supplier["ybm_api_base"],
                ybm_token_value,
            )
            save_dashboard_secret(
                app_config,
                updated_supplier["ybm_token_env_var"],
                ybm_token_value,
            )
        save_supplier_configs(configs, config_path=supplier_config_path)
        job_runner.reload_scheduler(
            enabled=app_config.scheduler_enabled,
            mode=app_config.scheduler_mode,
        )

    @app.post("/suppliers/new")
    def supplier_create(
        request: Request,
        supplier_slug: str = Form(...),
        enabled: str | None = Form(None),
        scraper_adapter: str = Form(...),
        base_url: str = Form(...),
        ybm_token_env_var: str = Form(...),
        ybm_token_value: str = Form(""),
        output_dir: str = Form(...),
        catalog_update_policy: str = Form("delete_missing"),
        ybm_api_base: str = Form("https://connect.yourbarmate.com/api"),
        schedule_enabled: str | None = Form(None),
        schedule_frequency: str = Form("weekly"),
        schedule_weekday: str = Form("monday"),
        schedule_monthday: str = Form("1"),
        schedule_time: str = Form("03:30"),
        alert_email_to: str = Form(""),
        alert_minimum_failures: str = Form("10"),
        alert_failure_rate_percent: str = Form("5"),
        concurrency: str = Form(""),
        min_delay_seconds: str = Form(""),
        max_delay_seconds: str = Form(""),
        _: dict[str, str] = Depends(require_user),
    ) -> RedirectResponse:
        try:
            _save_supplier_and_reload_scheduler(
                {
                    "supplier_slug": supplier_slug,
                    "enabled": parse_bool_form(enabled),
                    "scraper_adapter": scraper_adapter,
                    "base_url": base_url,
                    "ybm_token_env_var": ybm_token_env_var,
                    "output_dir": output_dir,
                    "catalog_update_policy": catalog_update_policy,
                    "ybm_api_base": ybm_api_base,
                    "schedule_enabled": parse_bool_form(schedule_enabled),
                    "schedule_frequency": schedule_frequency,
                    "schedule_weekday": schedule_weekday,
                    "schedule_monthday": schedule_monthday,
                    "schedule_time": schedule_time,
                    "alert_email_to": alert_email_to,
                    "alert_minimum_failures": alert_minimum_failures,
                    "alert_failure_rate_percent": alert_failure_rate_percent,
                    "concurrency": concurrency,
                    "min_delay_seconds": min_delay_seconds,
                    "max_delay_seconds": max_delay_seconds,
                },
                create=True,
                ybm_token_value=ybm_token_value,
            )
        except Exception as exc:
            return RedirectResponse(
                f"/suppliers/new?error={str(exc).replace(' ', '+')}",
                status_code=302,
            )
        notice = "Supplier created."
        return RedirectResponse(
            f"/suppliers/{supplier_slug}?notice={notice.replace(' ', '+')}",
            status_code=302,
        )

    @app.post("/suppliers/{supplier_slug}/edit")
    def supplier_update(
        supplier_slug: str,
        enabled: str | None = Form(None),
        scraper_adapter: str = Form(...),
        base_url: str = Form(...),
        ybm_token_env_var: str = Form(...),
        ybm_token_value: str = Form(""),
        output_dir: str = Form(...),
        catalog_update_policy: str = Form("delete_missing"),
        ybm_api_base: str = Form("https://connect.yourbarmate.com/api"),
        schedule_enabled: str | None = Form(None),
        schedule_frequency: str = Form("weekly"),
        schedule_weekday: str = Form("monday"),
        schedule_monthday: str = Form("1"),
        schedule_time: str = Form("03:30"),
        alert_email_to: str = Form(""),
        alert_minimum_failures: str = Form("10"),
        alert_failure_rate_percent: str = Form("5"),
        concurrency: str = Form(""),
        min_delay_seconds: str = Form(""),
        max_delay_seconds: str = Form(""),
        _: dict[str, str] = Depends(require_user),
    ) -> RedirectResponse:
        try:
            _save_supplier_and_reload_scheduler(
                {
                    "supplier_slug": supplier_slug,
                    "enabled": parse_bool_form(enabled),
                    "scraper_adapter": scraper_adapter,
                    "base_url": base_url,
                    "ybm_token_env_var": ybm_token_env_var,
                    "output_dir": output_dir,
                    "catalog_update_policy": catalog_update_policy,
                    "ybm_api_base": ybm_api_base,
                    "schedule_enabled": parse_bool_form(schedule_enabled),
                    "schedule_frequency": schedule_frequency,
                    "schedule_weekday": schedule_weekday,
                    "schedule_monthday": schedule_monthday,
                    "schedule_time": schedule_time,
                    "alert_email_to": alert_email_to,
                    "alert_minimum_failures": alert_minimum_failures,
                    "alert_failure_rate_percent": alert_failure_rate_percent,
                    "concurrency": concurrency,
                    "min_delay_seconds": min_delay_seconds,
                    "max_delay_seconds": max_delay_seconds,
                },
                create=False,
                ybm_token_value=ybm_token_value,
            )
        except Exception as exc:
            return RedirectResponse(
                f"/suppliers/{supplier_slug}/edit?error={str(exc).replace(' ', '+')}",
                status_code=302,
            )
        notice = "Supplier updated."
        if ybm_token_value.strip():
            notice = "Supplier updated. YourBarMate token verified."
        return RedirectResponse(
            f"/suppliers/{supplier_slug}?notice={notice.replace(' ', '+')}",
            status_code=302,
        )

    @app.post("/suppliers/{supplier_slug}/archive")
    def archive_supplier(
        supplier_slug: str,
        _: dict[str, str] = Depends(require_user),
    ) -> RedirectResponse:
        configs = load_supplier_configs(supplier_config_path)
        updated = [
            replace(config, archived=True, enabled=False, schedule={"frequency": "disabled"})
            if config.supplier_slug == supplier_slug
            else config
            for config in configs
        ]
        if not any(config.supplier_slug == supplier_slug for config in configs):
            raise HTTPException(status_code=404, detail="Supplier not found.")
        save_supplier_configs(updated, config_path=supplier_config_path)
        job_runner.reload_scheduler(enabled=app_config.scheduler_enabled, mode=app_config.scheduler_mode)
        return RedirectResponse("/suppliers/archived?notice=Supplier+archived.", status_code=302)

    @app.post("/suppliers/{supplier_slug}/restore")
    def restore_supplier(
        supplier_slug: str,
        _: dict[str, str] = Depends(require_user),
    ) -> RedirectResponse:
        configs = load_supplier_configs(supplier_config_path)
        updated = [replace(config, archived=False) if config.supplier_slug == supplier_slug else config for config in configs]
        if not any(config.supplier_slug == supplier_slug for config in configs):
            raise HTTPException(status_code=404, detail="Supplier not found.")
        save_supplier_configs(updated, config_path=supplier_config_path)
        job_runner.reload_scheduler(enabled=app_config.scheduler_enabled, mode=app_config.scheduler_mode)
        return RedirectResponse(f"/suppliers/{supplier_slug}?notice=Supplier+restored.", status_code=302)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_detail(
        job_id: int,
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        job = get_job(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        progress = build_job_progress(job, app_config)
        if progress["log_group"]:
            job["cloudwatch_log_group"] = progress["log_group"]
        if progress["log_stream"]:
            job["cloudwatch_log_stream"] = progress["log_stream"]
        run_summary = progress["run_summary"]
        sync_report = read_json_file(Path(job["sync_report_path"])) if job.get("sync_report_path") else {}
        return templates.TemplateResponse(
            request,
            "job_detail.html",
            template_context(
                request,
                job=job,
                uploaded_count=progress["uploaded_count"],
                scraped_count=progress["scraped_count"],
                found_count=progress["found_count"],
                processed_count=progress["processed_count"],
                total_count=progress["total_count"],
                progress_phase=progress["phase"],
                errors=progress["errors"],
                run_summary=run_summary,
                sync_report=sync_report,
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            ),
        )

    @app.post("/jobs/{job_id}/stop")
    def stop_job(
        job_id: int,
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> RedirectResponse:
        try:
            job_runner.stop_job(job_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Job not found.")
        except Exception as exc:
            return RedirectResponse(
                f"/jobs/{job_id}?error={str(exc).replace(' ', '+')}",
                status_code=302,
            )
        return RedirectResponse(
            f"/jobs/{job_id}?notice=Stop+requested.",
            status_code=302,
        )

    @app.get("/system", response_class=HTMLResponse)
    def system_page(
        request: Request,
        _: dict[str, str] = Depends(require_user),
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "system.html",
            template_context(
                request,
                health=system_health(app_config),
                supplier_count=len(load_supplier_configs(supplier_config_path)),
            ),
        )

    @app.get("/api/health")
    def api_health(_: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
        return system_health(app_config)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/suppliers")
    def api_suppliers(_: dict[str, str] = Depends(require_user)) -> list[dict[str, Any]]:
        return supplier_health_summary(conn, app_config)

    @app.get("/api/suppliers/{supplier_slug}")
    def api_supplier(
        supplier_slug: str, _: dict[str, str] = Depends(require_user)
    ) -> dict[str, Any]:
        summaries = supplier_health_summary(conn, app_config)
        selected = next(
            (summary for summary in summaries if summary["supplier_slug"] == supplier_slug),
            None,
        )
        if selected is None:
            raise HTTPException(status_code=404, detail="Supplier not found.")
        return selected

    def _queue_supplier_job(
        supplier_slug: str,
        job_type: str,
        request: Request,
    ) -> JSONResponse:
        user = require_user(request)
        try:
            supplier = supplier_by_slug(supplier_slug, app_config)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Supplier not found.") from exc
        if supplier["archived"]:
            raise HTTPException(status_code=409, detail="Supplier is archived. Restore it before running jobs.")
        if job_type == "scrape_only" and not supplier["scrape_only"]:
            raise HTTPException(status_code=410, detail="Separate Scrape runs have been removed. Use Scrape + Sync instead.")
        if supplier["scrape_only"] and job_type != "scrape_only":
            raise HTTPException(status_code=409, detail="This supplier supports read-only catalogue runs.")
        try:
            command = build_job_command(
                supplier_slug,
                job_type,
                env_file=app_config.resolved_env_path(),
            )
            job_id = queue_job(
                conn,
                supplier_slug=supplier_slug,
                job_type=job_type,
                requested_by=user["username"],
                env_file_ref=str(app_config.resolved_env_path()),
                command=command,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return JSONResponse({"job_id": job_id, "job_type": job_type, "status": "queued"}, status_code=202)

    @app.post("/api/suppliers/{supplier_slug}/jobs/dry-run")
    def api_queue_dry_run(supplier_slug: str, request: Request) -> JSONResponse:
        return _queue_supplier_job(supplier_slug, "scrape_dry_run", request)

    @app.post("/api/suppliers/{supplier_slug}/jobs/scrape")
    def api_queue_scrape_only(supplier_slug: str, request: Request) -> JSONResponse:
        return _queue_supplier_job(supplier_slug, "scrape_only", request)

    @app.post("/api/suppliers/{supplier_slug}/jobs/run-sync")
    def api_queue_run_sync(supplier_slug: str, request: Request) -> JSONResponse:
        return _queue_supplier_job(supplier_slug, "scrape_and_sync", request)

    @app.post("/api/suppliers/{supplier_slug}/jobs/sync-from-export")
    def api_queue_sync_from_export(supplier_slug: str, request: Request) -> JSONResponse:
        require_user(request)
        raise HTTPException(
            status_code=410,
            detail="Separate Sync runs have been removed. Use Scrape + Sync instead.",
        )

    @app.get("/api/jobs")
    def api_jobs(
        supplier_slug: str | None = None,
        _: dict[str, str] = Depends(require_user),
    ) -> list[dict[str, Any]]:
        return list_jobs(conn, supplier_slug=supplier_slug, limit=100)

    @app.get("/api/jobs/{job_id}")
    def api_job(job_id: int, _: dict[str, str] = Depends(require_user)) -> dict[str, Any]:
        job = get_job(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return job

    @app.get("/api/jobs/{job_id}/logs")
    def api_job_logs(
        job_id: int, _: dict[str, str] = Depends(require_user)
    ) -> dict[str, Any]:
        job = get_job(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        progress = build_job_progress(job, app_config)
        return {
            "job_id": job_id,
            "status": job.get("status"),
            "requested_at": job.get("requested_at"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "exit_code": job.get("exit_code"),
            "remote_status": job.get("remote_status"),
            "has_run_summary": bool(progress["run_summary"]),
            "uploaded_count": progress["uploaded_count"],
            "created_count": progress["created_count"],
            "updated_count": progress["updated_count"],
            "failed_count": progress["failed_count"],
            "scraped_count": progress["scraped_count"],
            "found_count": progress["found_count"],
            "processed_count": progress["processed_count"],
            "total_count": progress["total_count"],
            "phase": progress["phase"],
            "errors": progress["errors"],
            "cloudwatch_log_group": progress["log_group"],
            "cloudwatch_log_stream": progress["log_stream"],
        }

    @app.get("/artifacts")
    def artifact_download(
        path: str,
        _: dict[str, str] = Depends(require_user),
    ) -> FileResponse:
        try:
            resolved = resolve_allowed_artifact(path, app_config)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not resolved.exists():
            raise HTTPException(status_code=404, detail="Artifact not found.")
        return FileResponse(resolved)

    return app

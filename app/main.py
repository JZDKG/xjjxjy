from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from os import getenv
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates


BASE_URL = "https://jxjy.rst.xinjiang.gov.cn:38080/nce"
REFRESH_TOKEN_URL = getenv("COURSEBOT_REFRESH_TOKEN_URL", "").strip() or f"{BASE_URL}/student/login"
PROGRESS_REPORT_INTERVAL_SECONDS = 120.0
PROGRESS_TICK_SECONDS = 0.5
STRICT_BROWSER_SIMULATION = getenv("COURSEBOT_STRICT_SIMULATION", "1").lower() not in {"0", "false", "no"}
PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = Path(getenv("COURSEBOT_STATE_DIR", str(PROJECT_ROOT / "runtime")))
TASK_STATE_FILE = RUNTIME_DIR / "tasks.json"
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
ACTIVE_STATES = {"starting", "renewing", "running", "paused"}
RECOVERABLE_STATES = ACTIVE_STATES | {"token_expired", "needs_reauth"}
BATCH_ACTIVE_STATES = {"starting", "renewing", "running", "paused"}
logger = logging.getLogger("coursebot")


def _resource_path(relative: str) -> str:
    base = getattr(sys, "_MEIPASS", None)
    return str((Path(base) if base else PROJECT_ROOT) / relative)


def _clean_token(value: Optional[str]) -> str:
    return "".join((value or "").split())


def _course_key(student_course_id: str, topic_id: str, course_id: str) -> str:
    return student_course_id or f"{topic_id}:{course_id}"


class TokenExpiredError(RuntimeError):
    pass


class Credentials:
    def __init__(self, access_token: str, refresh_token: Optional[str] = None):
        self.access_token = _clean_token(access_token)
        self.refresh_token = _clean_token(refresh_token) or None
        self.version = 0


class SectionProgress:
    def __init__(self, section_id: str, name: str, total: int, learned: int, playback: int):
        self.section_id = section_id
        self.name = name
        self.total_seconds = total
        self.done_seconds = learned
        self.playback_seconds = playback
        self.status = "pending"
        self.error: Optional[str] = None

    def snapshot(self) -> Dict[str, Any]:
        return self.__dict__.copy()

    @classmethod
    def from_snapshot(cls, value: Dict[str, Any]) -> "SectionProgress":
        section = cls(
            str(value.get("section_id", "")), str(value.get("name", "")),
            int(value.get("total_seconds", 0) or 0), int(value.get("done_seconds", 0) or 0),
            int(value.get("playback_seconds", 0) or 0),
        )
        section.status = str(value.get("status", "pending"))
        section.error = value.get("error") or None
        return section


class CourseTask(Credentials):
    def __init__(
        self, task_id: str, course_id: str, topic_id: str, student_course_id: str,
        access_token: str, refresh_token: Optional[str], batch_id: Optional[str] = None,
    ):
        super().__init__(access_token, refresh_token)
        self.task_id = task_id
        self.course_id = str(course_id)
        self.special_topic_id = str(topic_id)
        self.student_course_id = str(student_course_id)
        self.course_key = _course_key(self.student_course_id, self.special_topic_id, self.course_id)
        self.batch_id = batch_id
        self.state = "starting"
        self.control_state = "starting"
        self.message = "正在验证课程与凭据…"
        self.sections: List[SectionProgress] = []
        self.runner: Optional[asyncio.Task[None]] = None
        self.generation = 1
        self.active_course_id: Optional[str] = None
        self.active_section_id: Optional[str] = None
        self.active_student_section_id: Optional[str] = None
        self.active_playback_seconds: Optional[float] = None

    def snapshot(self) -> Dict[str, Any]:
        # Tokens intentionally never reach disk.
        return {
            "task_id": self.task_id,
            "course_id": self.course_id,
            "special_topic_id": self.special_topic_id,
            "student_course_id": self.student_course_id,
            "state": self.state,
            "message": self.message,
            "sections": [item.snapshot() for item in self.sections],
            "active": {
                "course_id": self.active_course_id,
                "section_id": self.active_section_id,
                "student_section_id": self.active_student_section_id,
                "playback_seconds": self.active_playback_seconds,
            },
        }


class CourseQueueItem:
    def __init__(self, course_id: str, student_course_id: str, name: str):
        self.course_id = str(course_id)
        self.student_course_id = str(student_course_id)
        self.name = str(name)
        self.state = "pending"
        self.error: Optional[str] = None

    def snapshot(self) -> Dict[str, Any]:
        return self.__dict__.copy()

    @classmethod
    def from_snapshot(cls, value: Dict[str, Any]) -> "CourseQueueItem":
        item = cls(value.get("course_id", ""), value.get("student_course_id", ""), value.get("name", ""))
        item.state = str(value.get("state", "pending"))
        item.error = value.get("error") or None
        return item


class BatchTask(Credentials):
    def __init__(
        self, task_id: str, topic_id: str, access_token: str, refresh_token: Optional[str],
        courses: List[CourseQueueItem],
    ):
        super().__init__(access_token, refresh_token)
        self.task_id = task_id
        self.special_topic_id = str(topic_id)
        self.courses = courses
        self.current_index = 0
        self.current_course_task_id: Optional[str] = None
        self.state = "starting"
        self.control_state = "starting"
        self.message = "正在创建自动课程队列…"
        self.runner: Optional[asyncio.Task[None]] = None
        self.generation = 1

    def snapshot(self) -> Dict[str, Any]:
        # Tokens intentionally never reach disk.
        return {
            "task_id": self.task_id,
            "special_topic_id": self.special_topic_id,
            "courses": [item.snapshot() for item in self.courses],
            "current_index": self.current_index,
            "current_course_task_id": self.current_course_task_id,
            "state": self.state,
            "message": self.message,
        }


TASKS: Dict[str, CourseTask] = {}
COURSE_TASKS: Dict[str, str] = {}
TASKS_LOCK = asyncio.Lock()
BATCHES: Dict[str, BatchTask] = {}
BATCHES_LOCK = asyncio.Lock()


def _parse_hms(value: Any) -> int:
    if not isinstance(value, str):
        return 0
    try:
        hours, minutes, seconds = value.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds)
    except ValueError:
        return 0


def _seconds(value: Any, fallback: int = 0) -> float:
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if isinstance(value, str):
        try:
            return max(0.0, float(value))
        except ValueError:
            return float(_parse_hms(value))
    return float(fallback)


def _leaf_sections(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in items:
        info = item.get("sectionDirectoryInfo")
        info = info if isinstance(info, dict) else item
        children = item.get("sectionDirectoryInfos") or []
        if children:
            result.extend(_leaf_sections(children))
        elif isinstance(info, dict):
            result.append(info)
    return result


def _api_headers(access_token: str) -> Dict[str, str]:
    return {
        "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Access_Token": _clean_token(access_token), "Cache-Control": "no-cache",
        "Pragma": "no-cache", "Content-Type": "application/json",
        "Origin": "https://jxjy.rst.xinjiang.gov.cn",
        "Referer": "https://jxjy.rst.xinjiang.gov.cn/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
        "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
    }


def _refresh_headers() -> Dict[str, str]:
    headers = _api_headers("")
    headers.pop("Access_Token")
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return headers


def _payload(response: httpx.Response, operation: str) -> Any:
    try:
        payload = response.json()
    except ValueError as exc:
        response.raise_for_status()
        raise RuntimeError(f"{operation} 返回了非 JSON 内容: {response.text[:500]}") from exc
    if not isinstance(payload, dict):
        response.raise_for_status()
        return payload
    status, code = payload.get("status"), payload.get("code")
    metadata = payload.get("metadata")
    expired = isinstance(metadata, dict) and metadata.get("type") == "CredentialsExpired"
    if status == 403 and (code == 13 or expired):
        raise TokenExpiredError(str(payload.get("message") or "当前登录账户已过期"))
    response.raise_for_status()
    if status not in (None, 200) or code not in (None, 0):
        raise RuntimeError(
            f"{operation} 业务失败: status={status}, code={code}, message={payload.get('message', '')}"
        )
    return payload


async def _refresh(client: httpx.AsyncClient, credentials: Credentials) -> None:
    if not credentials.refresh_token:
        raise TokenExpiredError("没有可用的 Refresh_Token")
    try:
        response = await client.post(
            REFRESH_TOKEN_URL, headers=_refresh_headers(),
            data={"refresh_token": credentials.refresh_token},
        )
        payload = _payload(response, "refresh token")
        data = payload.get("data") if isinstance(payload, dict) else None
        access = _clean_token(data.get("access_token")) if isinstance(data, dict) else ""
        refresh = _clean_token(data.get("refresh_token")) if isinstance(data, dict) else ""
    except (httpx.HTTPError, RuntimeError, TokenExpiredError) as exc:
        raise TokenExpiredError(f"刷新令牌失败：{exc}") from exc
    if not access or not refresh:
        raise TokenExpiredError("刷新令牌接口未返回有效的新令牌")
    credentials.access_token, credentials.refresh_token = access, refresh
    credentials.version += 1


async def _post(
    client: httpx.AsyncClient, credentials: Credentials, path: str,
    body: Dict[str, Any], operation: str,
) -> Any:
    response = await client.post(f"{BASE_URL}{path}", headers=_api_headers(credentials.access_token), json=body)
    try:
        return _payload(response, operation)
    except TokenExpiredError:
        await _refresh(client, credentials)
        response = await client.post(f"{BASE_URL}{path}", headers=_api_headers(credentials.access_token), json=body)
        return _payload(response, operation)


async def _query_sections(
    client: httpx.AsyncClient, credentials: Credentials, course_id: str, topic_id: str
) -> Tuple[Any, List[Dict[str, Any]]]:
    payload = await _post(
        client, credentials, "/studentCourse/queryStudentSection",
        {"courseId": str(course_id), "specialTopicId": topic_id}, "queryStudentSection",
    )
    sections = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(sections, list):
        raise RuntimeError("未获取到章节列表")
    return payload, sections


def _study_body(task: CourseTask, course_id: str, section_id: str, student_section_id: Optional[str], current: float) -> Dict[str, Any]:
    return {
        "specialTopicId": task.special_topic_id, "courseId": str(course_id),
        "studentSectionId": student_section_id or "",
        "sectionId": int(section_id) if section_id.isdigit() else section_id,
        "studyDuration": round(current, 2),
    }


async def _record(client: httpx.AsyncClient, task: CourseTask, course_id: str) -> None:
    await _post(client, task, "/studentCourse/recordStudyingCourse", {"courseId": str(course_id)}, "recordStudyingCourse")


async def _add_duration(client: httpx.AsyncClient, task: CourseTask, course_id: str, section_id: str, student_section_id: Optional[str], current: float) -> Optional[str]:
    payload = await _post(
        client, task, "/studentCourse/addStudyDuration",
        _study_body(task, course_id, section_id, student_section_id, current), "addStudyDuration",
    )
    if isinstance(payload, str) and payload:
        return payload
    data = payload.get("data") if isinstance(payload, dict) else None
    return data if isinstance(data, str) and data else student_section_id


async def _save_last(client: httpx.AsyncClient, task: CourseTask, course_id: str, section_id: str, student_section_id: Optional[str], current: float) -> None:
    await _post(
        client, task, "/studentCourse/saveLastStudyDuration",
        _study_body(task, course_id, section_id, student_section_id, current), "saveLastStudyDuration",
    )


def _set_active(task: CourseTask, course_id: str, section_id: str, student_section_id: Optional[str], current: float) -> None:
    task.active_course_id, task.active_section_id = str(course_id), str(section_id)
    task.active_student_section_id, task.active_playback_seconds = student_section_id, round(current, 2)


async def _flush(task: CourseTask) -> None:
    if not all((task.access_token, task.active_course_id, task.active_section_id)) or task.active_playback_seconds is None:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            student_section_id = await _add_duration(
                client, task, task.active_course_id, task.active_section_id,
                task.active_student_section_id, task.active_playback_seconds,
            )
            task.active_student_section_id = student_section_id
            await _save_last(
                client, task, task.active_course_id, task.active_section_id,
                student_section_id, task.active_playback_seconds,
            )
    except Exception as exc:
        logger.info("Could not flush task %s: %s", task.task_id, exc)


def _release_locked(task: CourseTask) -> None:
    if COURSE_TASKS.get(task.course_key) == task.task_id:
        COURSE_TASKS.pop(task.course_key, None)


def _write_state(payload: Dict[str, Any]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    temp = TASK_STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(TASK_STATE_FILE)


async def _persist() -> None:
    async with TASKS_LOCK:
        courses = [task.snapshot() for task in TASKS.values() if task.state in RECOVERABLE_STATES]
    async with BATCHES_LOCK:
        batches = [batch.snapshot() for batch in BATCHES.values() if batch.state in BATCH_ACTIVE_STATES | {"token_expired", "needs_reauth"}]
    try:
        await asyncio.to_thread(_write_state, {"courses": courses, "batches": batches})
    except Exception:
        logger.exception("Could not persist task state")


async def _restore() -> None:
    try:
        raw = await asyncio.to_thread(TASK_STATE_FILE.read_text, encoding="utf-8")
        records = json.loads(raw)
    except FileNotFoundError:
        return
    except Exception:
        logger.exception("Could not restore task state")
        return
    # Accept the original list-only format so existing local task state stays usable.
    course_records = records if isinstance(records, list) else records.get("courses", []) if isinstance(records, dict) else []
    batch_records = records.get("batches", []) if isinstance(records, dict) else []
    if not isinstance(course_records, list):
        course_records = []
    async with TASKS_LOCK:
        for item in course_records:
            if not isinstance(item, dict) or not item.get("task_id"):
                continue
            task = CourseTask(
                str(item["task_id"]), str(item.get("course_id", "")),
                str(item.get("special_topic_id", "")), str(item.get("student_course_id", "")), "", None,
            )
            task.sections = [SectionProgress.from_snapshot(value) for value in item.get("sections", []) if isinstance(value, dict)]
            active = item.get("active") if isinstance(item.get("active"), dict) else {}
            task.active_course_id = active.get("course_id")
            task.active_section_id = active.get("section_id")
            task.active_student_section_id = active.get("student_section_id")
            task.active_playback_seconds = active.get("playback_seconds")
            task.state, task.control_state = "needs_reauth", "needs_reauth"
            task.message = "服务重启后已保存进度；请重新授权后继续。"
            TASKS[task.task_id], COURSE_TASKS[task.course_key] = task, task.task_id
    if not isinstance(batch_records, list):
        return
    async with BATCHES_LOCK:
        for item in batch_records:
            if not isinstance(item, dict) or not item.get("task_id"):
                continue
            courses = [CourseQueueItem.from_snapshot(value) for value in item.get("courses", []) if isinstance(value, dict)]
            batch = BatchTask(str(item["task_id"]), str(item.get("special_topic_id", "")), "", None, courses)
            batch.current_index = min(max(int(item.get("current_index", 0) or 0), 0), len(courses))
            batch.current_course_task_id = item.get("current_course_task_id") or None
            batch.state = batch.control_state = "needs_reauth"
            batch.message = "服务重启后已保存课程队列；请重新授权后继续。"
            BATCHES[batch.task_id] = batch


async def _shutdown() -> None:
    async with TASKS_LOCK:
        active = [task for task in TASKS.values() if task.state in ACTIVE_STATES]
        for task in active:
            task.generation += 1
            task.state = task.control_state = "needs_reauth"
            task.message = "服务重启后已保存进度；请重新授权后继续。"
    await asyncio.gather(*(_flush(task) for task in active), return_exceptions=True)
    async with BATCHES_LOCK:
        active_batches = [batch for batch in BATCHES.values() if batch.state in BATCH_ACTIVE_STATES]
        for batch in active_batches:
            batch.generation += 1
            batch.state = batch.control_state = "needs_reauth"
            batch.message = "服务重启后已保存课程队列；请重新授权后继续。"
    await _persist()


@asynccontextmanager
async def lifespan(_: FastAPI):
    await _restore()
    yield
    await _shutdown()


app = FastAPI(title="Course Bot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=_resource_path("static")), name="static")
templates = Jinja2Templates(directory=_resource_path("templates"))


@app.middleware("http")
async def local_security(request: Request, call_next: Any) -> Response:
    host = request.client.host if request.client else ""
    if host not in LOOPBACK_HOSTS:
        return PlainTextResponse("Course Bot 只允许本机访问。", status_code=403)
    response = await call_next(request)
    response.headers.update({
        "Cache-Control": "no-store, max-age=0", "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    })
    return response


def _render(name: str, context: Dict[str, Any], credentials: Optional[Credentials] = None, original_version: int = 0) -> HTMLResponse:
    response = templates.TemplateResponse(name, context)
    if credentials and credentials.version > original_version:
        response.headers["X-CourseBot-Access-Token"] = credentials.access_token
        response.headers["X-CourseBot-Refresh-Token"] = credentials.refresh_token or ""
        response.headers["X-CourseBot-Token-Version"] = str(credentials.version)
    return response


def _run_panel_error(request: Request, message: str) -> HTMLResponse:
    return _render("partials/result.html", {"request": request, "status_code": 400, "text": message})


async def _reserve(
    course_id: str, topic_id: str, student_course_id: str, access_token: str,
    refresh_token: Optional[str], batch_id: Optional[str] = None,
) -> Tuple[CourseTask, bool]:
    key = _course_key(student_course_id, topic_id, course_id)
    async with TASKS_LOCK:
        old = TASKS.get(COURSE_TASKS.get(key, ""))
        if old and old.state in ACTIVE_STATES:
            if batch_id:
                old.batch_id = batch_id
            return old, False
        if old and old.state in {"token_expired", "needs_reauth"}:
            old.access_token = _clean_token(access_token)
            if refresh_token:
                old.refresh_token = _clean_token(refresh_token)
            old.version += 1
            old.generation += 1
            old.batch_id = batch_id
            old.state = old.control_state = "renewing"
            old.message = "正在重新验证并恢复任务…"
            task = old
        else:
            if old:
                _release_locked(old)
            task = CourseTask(str(uuid.uuid4()), course_id, topic_id, student_course_id, access_token, refresh_token, batch_id)
            TASKS[task.task_id], COURSE_TASKS[key] = task, task.task_id
    await _persist()
    return task, True


async def _start_runner(task: CourseTask, sections: List[Dict[str, Any]]) -> None:
    async with TASKS_LOCK:
        if task.control_state not in {"starting", "renewing"}:
            return
        task.state = task.control_state = "running"
        task.message = "正在按真实播放时间学习。"
        task.runner = asyncio.create_task(_study(task, sections, task.generation), name=f"course-{task.task_id}")
    await _persist()


async def _study(task: CourseTask, payload: List[Dict[str, Any]], generation: int) -> None:
    active: Optional[SectionProgress] = None
    try:
        if STRICT_BROWSER_SIMULATION and not task.refresh_token:
            raise RuntimeError("严格网页模拟模式要求 Refresh_Token")
        infos = _leaf_sections(payload)
        if not infos:
            raise RuntimeError("未找到可播放章节")
        task.sections.clear()
        for info in infos:
            total = int(_seconds(info.get("sectionDuration")) or _parse_hms(info.get("allSumDuration")))
            learned = int(_seconds(info.get("studyDuration"), _parse_hms(info.get("studySumDuration"))))
            playback = int(min(_seconds(info.get("lastStudyDuration")), total))
            task.sections.append(SectionProgress(str(info.get("sectionId")), str(info.get("sectionName") or info.get("sectionId")), total, learned, playback))
        await _persist()

        async with httpx.AsyncClient(timeout=20) as client:
            for index, section in enumerate(task.sections):
                if generation != task.generation:
                    return
                if section.total_seconds <= 0 or section.done_seconds >= section.total_seconds:
                    section.status = "done"
                    continue
                active, section.status = section, "running"
                info = infos[index]
                course_id = str(info.get("courseId") or task.course_id)
                student_section_id = info.get("studentSectionId")
                current = min(_seconds(info.get("lastStudyDuration")), float(section.total_seconds))
                _set_active(task, course_id, section.section_id, student_section_id, current)
                last_tick = last_report = time.monotonic()
                paused = False

                await _record(client, task, course_id)
                student_section_id = await _add_duration(client, task, course_id, section.section_id, student_section_id, current)
                _set_active(task, course_id, section.section_id, student_section_id, current)
                await _persist()

                while current < section.total_seconds:
                    await asyncio.sleep(PROGRESS_TICK_SECONDS)
                    now = time.monotonic()
                    elapsed = now - last_tick
                    last_tick = now
                    if generation != task.generation:
                        return
                    if task.control_state in {"cancelled", "stopping"}:
                        student_section_id = await _add_duration(
                            client, task, course_id, section.section_id,
                            student_section_id, current,
                        )
                        _set_active(task, course_id, section.section_id, student_section_id, current)
                        await _save_last(client, task, course_id, section.section_id, student_section_id, current)
                        section.status = "cancelled" if task.control_state == "cancelled" else "pending"
                        if task.control_state == "cancelled":
                            _release_locked(task)
                        await _persist()
                        return
                    if task.control_state == "paused":
                        if not paused:
                            current = min(current + elapsed, float(section.total_seconds))
                            section.playback_seconds = int(current)
                            section.done_seconds = max(section.done_seconds, int(current))
                            student_section_id = await _add_duration(client, task, course_id, section.section_id, student_section_id, current)
                            await _save_last(client, task, course_id, section.section_id, student_section_id, current)
                            _set_active(task, course_id, section.section_id, student_section_id, current)
                            last_report, paused = time.monotonic(), True
                            await _persist()
                        continue
                    if paused:
                        await _record(client, task, course_id)
                        student_section_id = await _add_duration(client, task, course_id, section.section_id, student_section_id, current)
                        _set_active(task, course_id, section.section_id, student_section_id, current)
                        last_report, paused = time.monotonic(), False
                        await _persist()
                        continue
                    current = min(current + elapsed, float(section.total_seconds))
                    section.playback_seconds = int(current)
                    section.done_seconds = max(section.done_seconds, int(current))
                    _set_active(task, course_id, section.section_id, student_section_id, current)
                    if current >= section.total_seconds or now - last_report >= PROGRESS_REPORT_INTERVAL_SECONDS:
                        student_section_id = await _add_duration(client, task, course_id, section.section_id, student_section_id, current)
                        _set_active(task, course_id, section.section_id, student_section_id, current)
                        last_report = time.monotonic()
                        await _persist()
                section.playback_seconds = section.done_seconds = section.total_seconds
                section.status = "done"
                await _save_last(client, task, course_id, section.section_id, student_section_id, float(section.total_seconds))
                await _persist()
        if generation == task.generation and task.control_state == "running":
            task.state = task.control_state = "done"
            task.message = "课程学习完成"
            _release_locked(task)
            await _persist()
    except asyncio.CancelledError:
        raise
    except TokenExpiredError as exc:
        if active:
            active.status, active.error = "error", str(exc)
        task.state = task.control_state = "token_expired"
        task.message = f"令牌已失效，请重新授权后继续：{exc}"
        await _persist()
    except Exception as exc:
        logger.exception("Course task failed")
        if active:
            active.status, active.error = "error", str(exc)
        task.state = task.control_state = "error"
        task.message = str(exc)
        _release_locked(task)
        await _persist()
    finally:
        if generation == task.generation:
            task.runner = None


def _course_list_body(topic_id: str, page_number: int = 1, page_size: int = 100, query_all: bool = False) -> Dict[str, Any]:
    return {
        "pageNumber": page_number, "pageSize": page_size, "queryAll": query_all,
        "queryParam": {
            "isNecessaryStudy": None, "sortRule": "A", "studyState": None,
            "examState": None, "remainExamFrequency": None, "specialTopicId": topic_id,
        },
    }


async def _query_all_courses(client: httpx.AsyncClient, credentials: Credentials, topic_id: str) -> List[CourseQueueItem]:
    first = await _post(
        client, credentials, "/studentSpecialTopic/queryCourseByStudentId",
        _course_list_body(topic_id, query_all=True), "queryCourseByStudentId",
    )
    data = first.get("data") if isinstance(first, dict) else None
    content = data.get("content") if isinstance(data, dict) else None
    if not isinstance(content, list):
        raise RuntimeError("未获取到课程列表")

    rows = list(content)
    total_pages = int(data.get("totalPages", 1) or 1) if isinstance(data, dict) else 1
    # Some deployments ignore queryAll; collect the remaining pages in their displayed order.
    for page in range(2, max(1, total_pages) + 1):
        payload = await _post(
            client, credentials, "/studentSpecialTopic/queryCourseByStudentId",
            _course_list_body(topic_id, page_number=page, query_all=False), "queryCourseByStudentId",
        )
        page_data = payload.get("data") if isinstance(payload, dict) else None
        page_rows = page_data.get("content") if isinstance(page_data, dict) else None
        if isinstance(page_rows, list):
            rows.extend(page_rows)

    seen: set[str] = set()
    queue: List[CourseQueueItem] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        course_id, student_course_id = str(row.get("courseId") or ""), str(row.get("studentCourseId") or "")
        key = _course_key(student_course_id, topic_id, course_id)
        if not course_id or key in seen:
            continue
        seen.add(key)
        queue.append(CourseQueueItem(course_id, student_course_id, str(row.get("courseName") or course_id)))
    if not queue:
        raise RuntimeError("课程列表中没有可执行的课程")
    return queue


async def _wait_for_batch_control(batch: BatchTask, generation: int) -> str:
    while generation == batch.generation:
        if batch.control_state == "cancelled":
            return "cancelled"
        if batch.control_state == "paused":
            await asyncio.sleep(PROGRESS_TICK_SECONDS)
            continue
        return "running"
    return "stopped"


async def _start_batch_runner(batch: BatchTask) -> None:
    async with BATCHES_LOCK:
        if batch.control_state not in {"starting", "renewing"}:
            return
        batch.state = batch.control_state = "running"
        batch.message = "正在按课程列表顺序执行。"
        batch.runner = asyncio.create_task(_run_batch(batch, batch.generation), name=f"batch-{batch.task_id}")
    await _persist()


async def _run_batch(batch: BatchTask, generation: int) -> None:
    current: Optional[CourseTask] = None
    item: Optional[CourseQueueItem] = None
    try:
        if STRICT_BROWSER_SIMULATION and not batch.refresh_token:
            raise RuntimeError("严格网页模拟模式要求 Refresh_Token")
        for index in range(batch.current_index, len(batch.courses)):
            if await _wait_for_batch_control(batch, generation) != "running":
                return
            item = batch.courses[index]
            batch.current_index, batch.current_course_task_id = index, None
            item.state, item.error = "running", None
            batch.message = f"正在执行第 {index + 1}/{len(batch.courses)} 门课程：{item.name}"
            await _persist()

            current, fresh = await _reserve(
                item.course_id, batch.special_topic_id, item.student_course_id,
                batch.access_token, batch.refresh_token, batch.task_id,
            )
            current.batch_id = batch.task_id
            batch.current_course_task_id = current.task_id

            if fresh:
                try:
                    async with httpx.AsyncClient(timeout=20) as client:
                        _, sections = await _query_sections(client, current, item.course_id, batch.special_topic_id)
                    await _start_runner(current, sections)
                except TokenExpiredError:
                    current.state = current.control_state = "token_expired"
                    raise
                except Exception:
                    current.state = current.control_state = "error"
                    _release_locked(current)
                    raise
            elif current.state == "paused":
                current.state = current.control_state = "running"

            # A previously started task can be attached to the queue; wait for its existing runner.
            runner = current.runner
            if runner is None:
                raise RuntimeError(f"课程 {item.name} 没有可等待的运行任务")
            await runner

            if current.version and (
                current.access_token != batch.access_token or current.refresh_token != batch.refresh_token
            ):
                batch.access_token, batch.refresh_token = current.access_token, current.refresh_token
                batch.version += 1
            if current.state == "done":
                item.state, batch.current_index = "done", index + 1
                batch.current_course_task_id = None
                await _persist()
                continue
            if batch.control_state == "cancelled" or current.state == "cancelled":
                item.state = "cancelled"
                batch.state = batch.control_state = "cancelled"
                batch.message = "自动课程队列已取消。"
                await _persist()
                return
            if current.state in {"token_expired", "needs_reauth"}:
                item.state, item.error = "paused", current.message
                batch.state = batch.control_state = "token_expired"
                batch.message = f"课程“{item.name}”需要更新令牌后继续。"
                await _persist()
                return
            item.state, item.error = "error", current.message or "课程执行失败"
            batch.state = batch.control_state = "error"
            batch.message = f"课程“{item.name}”执行失败。"
            await _persist()
            return
        if generation == batch.generation and batch.control_state == "running":
            batch.state = batch.control_state = "done"
            batch.current_course_task_id = None
            batch.message = "课程队列已全部完成。"
            await _persist()
    except TokenExpiredError as exc:
        if item:
            item.state, item.error = "paused", str(exc)
        batch.state = batch.control_state = "token_expired"
        batch.message = f"令牌已失效，请更新后从当前课程继续：{exc}"
        await _persist()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Batch task failed")
        if item:
            item.state, item.error = "error", str(exc)
        batch.state = batch.control_state = "error"
        batch.message = str(exc)
        await _persist()
    finally:
        if generation == batch.generation:
            batch.runner = None


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return _render("index.html", {"request": request, "strict": STRICT_BROWSER_SIMULATION})


@app.post("/api/course/start", response_class=HTMLResponse)
async def start_course(
    request: Request, access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"), course_id: str = Form(..., alias="courseId"),
    student_course_id: str = Form(..., alias="studentCourseId"),
) -> HTMLResponse:
    access, refresh = _clean_token(access_token), _clean_token(refresh_token) or None
    if not access:
        return _run_panel_error(request, "请提供 Access_Token。")
    if STRICT_BROWSER_SIMULATION and not refresh:
        return _run_panel_error(request, "严格网页模拟模式需要 Refresh_Token；原网页也仅在存在该令牌时上报学习行为。")
    task, fresh = await _reserve(course_id, special_topic_id, student_course_id, access, refresh)
    if not fresh:
        return _render("partials/course_run.html", {"request": request, "status_code": 200, "raw": "同一课程已有运行任务，未重复启动。", "list": None, "code": 0, "task_id": task.task_id})
    version = task.version
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            payload, sections = await _query_sections(client, task, course_id, special_topic_id)
        await _start_runner(task, sections)
        return _render("partials/course_run.html", {"request": request, "status_code": 200, "raw": json.dumps(payload, ensure_ascii=False)[:8000], "list": sections, "code": payload.get("code"), "task_id": task.task_id}, task, version)
    except Exception as exc:
        task.state = task.control_state = "token_expired" if isinstance(exc, TokenExpiredError) else "error"
        task.message = str(exc)
        if task.state == "error":
            _release_locked(task)
        await _persist()
        return _render("partials/course_run.html", {"request": request, "status_code": "error", "raw": str(exc), "list": None, "code": None, "task_id": task.task_id})


@app.get("/api/course/progress", response_class=HTMLResponse)
async def course_progress(request: Request, task_id: str, token_version: int = 0) -> HTMLResponse:
    async with TASKS_LOCK:
        task = TASKS.get(task_id)
    response = _render("partials/course_progress.html", {"request": request, "task": task})
    if task and task.version > token_version:
        response.headers["X-CourseBot-Access-Token"] = task.access_token
        response.headers["X-CourseBot-Refresh-Token"] = task.refresh_token or ""
        response.headers["X-CourseBot-Token-Version"] = str(task.version)
    return response


@app.post("/api/course/control", response_class=HTMLResponse)
async def course_control(request: Request, task_id: str = Form(...), action: str = Form(...)) -> HTMLResponse:
    async with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return _render("partials/course_progress.html", {"request": request, "task": None})
        if action == "pause" and task.state == "running":
            task.state = task.control_state = "paused"
            task.message = "已暂停，并将保存当前位置。"
        elif action == "resume" and task.state == "paused":
            task.state = task.control_state = "running"
            task.message = "继续运行"
        elif action == "cancel" and task.state in RECOVERABLE_STATES:
            task.state = task.control_state = "cancelled"
            task.message = "已取消，正在保存当前位置。"
            if not task.runner:
                _release_locked(task)
    await _persist()
    return _render("partials/course_progress.html", {"request": request, "task": task})


@app.post("/api/course/renew-token", response_class=HTMLResponse)
async def renew_course_token(
    request: Request, task_id: str = Form(...), access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
) -> HTMLResponse:
    async with TASKS_LOCK:
        existing = TASKS.get(task_id)
    if not existing:
        return _render("partials/course_progress.html", {"request": request, "task": None})
    access, refresh = _clean_token(access_token), _clean_token(refresh_token) or None
    if existing.state not in {"token_expired", "needs_reauth"}:
        return _render("partials/course_progress.html", {"request": request, "task": existing})
    if not access or (STRICT_BROWSER_SIMULATION and not (refresh or existing.refresh_token)):
        existing.message = "请提供新的 Access_Token 和 Refresh_Token 后继续。"
        return _render("partials/course_progress.html", {"request": request, "task": existing})
    task, fresh = await _reserve(existing.course_id, existing.special_topic_id, existing.student_course_id, access, refresh)
    if not fresh:
        return _render("partials/course_progress.html", {"request": request, "task": task})
    version = task.version
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            _, sections = await _query_sections(client, task, task.course_id, task.special_topic_id)
        await _start_runner(task, sections)
    except Exception as exc:
        task.state = task.control_state = "token_expired" if isinstance(exc, TokenExpiredError) else "error"
        task.message = str(exc)
        await _persist()
    return _render("partials/course_progress.html", {"request": request, "task": task}, task, version)


@app.post("/api/course/lifecycle", response_class=HTMLResponse)
async def course_lifecycle(request: Request, task_id: str = Form(...), action: str = Form(...)) -> HTMLResponse:
    async with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return _render("partials/course_progress.html", {"request": request, "task": None})
        # 已暂停的任务没有运行中的计时循环；离页时只保存位置即可，不能把它误判为
        # 中断中的播放任务而强制重新授权。
        if action == "unload" and task.state in {"starting", "renewing", "running"}:
            task.generation += 1
            task.state = task.control_state = "needs_reauth"
            task.message = "页面已离开，正在保存当前位置；恢复时需重新授权。"
    if action == "unload":
        await _flush(task)
        await _persist()
    return _render("partials/course_progress.html", {"request": request, "task": task})


@app.post("/api/batch/start", response_class=HTMLResponse)
async def start_batch(
    request: Request, access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"),
) -> HTMLResponse:
    access, refresh = _clean_token(access_token), _clean_token(refresh_token) or None
    if not access:
        return _run_panel_error(request, "请提供 Access_Token。")
    if STRICT_BROWSER_SIMULATION and not refresh:
        return _run_panel_error(request, "严格网页模拟模式需要 Refresh_Token，自动课程队列无法在令牌过期后安全继续。")
    async with BATCHES_LOCK:
        existing = next((batch for batch in BATCHES.values() if batch.state in BATCH_ACTIVE_STATES), None)
    if existing:
        return _render("partials/batch_run.html", {"request": request, "batch_id": existing.task_id})

    credentials = Credentials(access, refresh)
    version = credentials.version
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            queue = await _query_all_courses(client, credentials, special_topic_id)
    except Exception as exc:
        return _run_panel_error(request, f"获取自动课程队列失败：{exc}")

    batch = BatchTask(str(uuid.uuid4()), special_topic_id, credentials.access_token, credentials.refresh_token, queue)
    async with BATCHES_LOCK:
        BATCHES[batch.task_id] = batch
    await _start_batch_runner(batch)
    return _render("partials/batch_run.html", {"request": request, "batch_id": batch.task_id}, credentials, version)


@app.get("/api/batch/progress", response_class=HTMLResponse)
async def batch_progress(request: Request, batch_id: str, token_version: int = 0) -> HTMLResponse:
    async with BATCHES_LOCK:
        batch = BATCHES.get(batch_id)
    if batch and batch.current_course_task_id:
        async with TASKS_LOCK:
            current = TASKS.get(batch.current_course_task_id)
        if current and current.version and (
            current.access_token != batch.access_token or current.refresh_token != batch.refresh_token
        ):
            batch.access_token, batch.refresh_token = current.access_token, current.refresh_token
            batch.version += 1
    return _render("partials/batch_progress.html", {"request": request, "batch": batch}, batch, token_version)


@app.post("/api/batch/control", response_class=HTMLResponse)
async def batch_control(request: Request, batch_id: str = Form(...), action: str = Form(...)) -> HTMLResponse:
    async with BATCHES_LOCK:
        batch = BATCHES.get(batch_id)
        if not batch:
            return _render("partials/batch_progress.html", {"request": request, "batch": None})
        course_task_id = batch.current_course_task_id
        restart = False
        if action == "pause" and batch.state == "running":
            batch.state = batch.control_state = "paused"
            batch.message = "队列已暂停，并将保存当前课程位置。"
        elif action == "resume" and batch.state == "paused":
            batch.state = batch.control_state = "running"
            batch.message = "继续按顺序执行课程。"
            if not batch.runner:
                batch.state = batch.control_state = "renewing"
                restart = True
        elif action == "cancel" and batch.state in BATCH_ACTIVE_STATES | {"token_expired", "needs_reauth"}:
            batch.state = batch.control_state = "cancelled"
            batch.message = "自动课程队列已取消，正在保存当前位置。"
    if course_task_id:
        async with TASKS_LOCK:
            course = TASKS.get(course_task_id)
            if course and action == "pause" and course.state == "running":
                course.state = course.control_state = "paused"
            elif course and action == "resume" and course.state == "paused":
                course.state = course.control_state = "running"
            elif course and action == "cancel" and course.state in RECOVERABLE_STATES:
                course.state = course.control_state = "cancelled"
                if not course.runner:
                    _release_locked(course)
    if restart:
        await _start_batch_runner(batch)
    else:
        await _persist()
    return _render("partials/batch_progress.html", {"request": request, "batch": batch})


@app.post("/api/batch/renew-token", response_class=HTMLResponse)
async def renew_batch_token(
    request: Request, batch_id: str = Form(...), access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
) -> HTMLResponse:
    async with BATCHES_LOCK:
        batch = BATCHES.get(batch_id)
        if not batch:
            return _render("partials/batch_progress.html", {"request": request, "batch": None})
        if batch.state not in {"token_expired", "needs_reauth"}:
            return _render("partials/batch_progress.html", {"request": request, "batch": batch})
        access, refresh = _clean_token(access_token), _clean_token(refresh_token) or batch.refresh_token
        if not access or (STRICT_BROWSER_SIMULATION and not refresh):
            batch.message = "请提供新的 Access_Token 和 Refresh_Token 后继续。"
            return _render("partials/batch_progress.html", {"request": request, "batch": batch})
        batch.access_token, batch.refresh_token = access, refresh
        batch.version += 1
        batch.generation += 1
        batch.state = batch.control_state = "renewing"
        batch.message = "正在重新验证当前课程并恢复队列…"
    version = batch.version - 1
    await _start_batch_runner(batch)
    return _render("partials/batch_progress.html", {"request": request, "batch": batch}, batch, version)


async def _student_api(credentials: Credentials, path: str, body: Dict[str, Any], operation: str) -> Any:
    async with httpx.AsyncClient(timeout=20) as client:
        return await _post(client, credentials, path, body, operation)


@app.post("/api/course/sections", response_class=HTMLResponse)
async def course_sections(
    request: Request, access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"), course_id: str = Form(..., alias="courseId"),
    student_course_id: Optional[str] = Form(None, alias="studentCourseId"),
) -> HTMLResponse:
    credentials, version = Credentials(access_token, refresh_token), 0
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            payload, sections = await _query_sections(client, credentials, course_id, special_topic_id)
        return _render("partials/sections.html", {"request": request, "status_code": 200, "raw": json.dumps(payload, ensure_ascii=False)[:8000], "list": sections, "code": payload.get("code")}, credentials, version)
    except Exception as exc:
        return _render("partials/sections.html", {"request": request, "status_code": "error", "raw": str(exc), "list": None, "code": None}, credentials, version)


@app.post("/api/student/info", response_class=HTMLResponse)
async def student_info(request: Request, access_token: str = Form(..., alias="Access_Token"), refresh_token: Optional[str] = Form(None, alias="Refresh_Token")) -> HTMLResponse:
    credentials, version = Credentials(access_token, refresh_token), 0
    try:
        payload = await _student_api(credentials, "/studentCourse/getByStudentId", {}, "getByStudentId")
        return _render("partials/student_info.html", {"request": request, "status_code": 200, "raw": json.dumps(payload, ensure_ascii=False)[:4000], "data": payload.get("data"), "code": payload.get("code")}, credentials, version)
    except Exception as exc:
        return _render("partials/student_info.html", {"request": request, "status_code": "error", "raw": str(exc), "data": None, "code": None}, credentials, version)


@app.post("/api/student/courses", response_class=HTMLResponse)
async def student_courses(
    request: Request, access_token: str = Form(..., alias="Access_Token"),
    refresh_token: Optional[str] = Form(None, alias="Refresh_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"), page_number: int = Form(1, alias="pageNumber"), page_size: int = Form(8, alias="pageSize"),
) -> HTMLResponse:
    credentials, version = Credentials(access_token, refresh_token), 0
    body = _course_list_body(special_topic_id, page_number, page_size, query_all=False)
    try:
        payload = await _student_api(credentials, "/studentSpecialTopic/queryCourseByStudentId", body, "queryCourseByStudentId")
        return _render("partials/courses.html", {"request": request, "status_code": 200, "raw": json.dumps(payload, ensure_ascii=False)[:6000], "data": payload.get("data"), "code": payload.get("code")}, credentials, version)
    except Exception as exc:
        return _render("partials/courses.html", {"request": request, "status_code": "error", "raw": str(exc), "data": None, "code": None}, credentials, version)


@app.get("/healthz")
async def healthz() -> Dict[str, str]:
    return {"status": "ok"}

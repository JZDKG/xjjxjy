from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from typing import Optional, Dict, Union, Any, List
import logging
import asyncio
import uuid
import sys
from pathlib import Path
import httpx


app = FastAPI(title="Course Bot")

BASE_URL: str = "https://jxjy.rst.xinjiang.gov.cn:38080/nce"


def _resource_path(relative: str) -> str:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return str(Path(base) / relative)
    # project root (../)
    return str((Path(__file__).resolve().parent.parent) / relative)


# Static files and templates (support PyInstaller)
app.mount("/static", StaticFiles(directory=_resource_path("static")), name="static")
templates = Jinja2Templates(directory=_resource_path("templates"))

# In-memory task store for course study progress
class SectionProgress:
    def __init__(self, section_id: str, name: str, total_s: int, done_s: int):
        self.section_id = section_id
        self.name = name
        self.total_seconds = total_s
        self.done_seconds = done_s
        self.status = "pending"  # pending|running|done|error
        self.error: Optional[str] = None

class CourseTask:
    def __init__(self, task_id: str, course_id: str, special_topic_id: str):
        self.task_id = task_id
        self.course_id = course_id
        self.special_topic_id = special_topic_id
        self.state = "running"  # running|done|error|cancelled|paused
        self.message: str = ""
        self.sections: List[SectionProgress] = []
        self.control_state: str = "running"  # running|paused|cancelled

TASKS: Dict[str, CourseTask] = {}
TASKS_LOCK = asyncio.Lock()

def _parse_hms_to_seconds(value: Optional[str]) -> int:
    if not value:
        return 0
    try:
        h, m, s = value.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    except Exception:
        return 0

def _browser_headers(access_token: str) -> Dict[str, str]:
    return {
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Access_Token": access_token,
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Origin": "https://jxjy.rst.xinjiang.gov.cn",
        "Referer": "https://jxjy.rst.xinjiang.gov.cn/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Google Chrome";v="141", "Not?A_Brand";v="8", "Chromium";v="141"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
    }

async def _run_course_study(task: CourseTask, access_token: str, sections_payload: List[Dict[str, Any]]) -> None:
    logger = logging.getLogger("coursebot")
    add_url = f"{BASE_URL}/studentCourse/addStudyDuration"
    headers = _browser_headers(access_token)

    try:
        # Initialize progress list
        for item in sections_payload:
            s = item.get("sectionDirectoryInfo", {})
            section_id = str(s.get("sectionId"))
            name = s.get("sectionName") or section_id
            total_s = _parse_hms_to_seconds(s.get("allSumDuration"))
            done_s = _parse_hms_to_seconds(s.get("studySumDuration"))
            task.sections.append(SectionProgress(section_id, name, total_s, done_s))

        # Iterate sections sequentially
        for idx, sp in enumerate(task.sections):
            if sp.total_seconds <= 0:
                sp.status = "done"
                continue
            if sp.done_seconds >= sp.total_seconds:
                sp.status = "done"
                continue

            sp.status = "running"

            # Locate the original section item for IDs
            s_item = sections_payload[idx].get("sectionDirectoryInfo", {})
            student_section_id = s_item.get("studentSectionId")
            course_id = s_item.get("courseId") or task.course_id

            # Begin from current studied seconds, increment by 100s every 2s
            current = max(0, sp.done_seconds)
            target = sp.total_seconds
            while current < target:
                # cooperative control: pause/cancel support
                while task.control_state == "paused":
                    await asyncio.sleep(0.5)
                if task.control_state == "cancelled":
                    sp.status = "cancelled"
                    task.state = "cancelled"
                    task.message = f"任务已取消（于章节 {sp.name}）"
                    return
                current = min(current + 100, target)
                body: Dict[str, Any] = {
                    "specialTopicId": task.special_topic_id,
                    "courseId": str(course_id),
                    "sectionId": int(sp.section_id) if str(sp.section_id).isdigit() else sp.section_id,
                    "studyDuration": current,
                }
                if student_section_id:
                    body["studentSectionId"] = student_section_id

                try:
                    async with httpx.AsyncClient(timeout=20) as client:
                        resp = await client.post(add_url, headers=headers, json=body)
                    logger.info("addStudyDuration %s -> %s", sp.section_id, resp.status_code)
                except Exception as exc:
                    sp.status = "error"
                    sp.error = str(exc)
                    task.state = "error"
                    task.message = f"章节 {sp.name} 更新失败: {exc}"
                    return

                sp.done_seconds = current
                await asyncio.sleep(2)

            sp.status = "done"

        if task.control_state != "cancelled":
            task.state = "done"
        task.message = "课程学习完成"
    except Exception as exc:
        task.state = "error"
        task.message = str(exc)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("index.html", {"request": request})


@app.post("/api/request", response_class=HTMLResponse)
async def make_request(
    request: Request,
    url: str = Form(...),
    token: Optional[str] = Form(None),
) -> HTMLResponse:
    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    status_code: Union[str, int]
    body_preview: str
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url, headers=headers)
        status_code = resp.status_code
        body_preview = resp.text[:2000]
    except Exception as exc:  # narrow later if needed
        status_code = "error"
        body_preview = str(exc)

    return templates.TemplateResponse(
        "partials/result.html",
        {"request": request, "status_code": status_code, "text": body_preview},
    )


@app.post("/api/course/start", response_class=HTMLResponse)
async def start_course(
    request: Request,
    access_token: str = Form(..., alias="Access_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"),
    course_id: str = Form(..., alias="courseId"),
    student_course_id: str = Form(..., alias="studentCourseId"),
) -> HTMLResponse:
    logger = logging.getLogger("coursebot")
    url: str = f"{BASE_URL}/studentCourse/queryStudentSection"
    headers: Dict[str, str] = {
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Access_Token": access_token,
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Origin": "https://jxjy.rst.xinjiang.gov.cn",
        "Referer": "https://jxjy.rst.xinjiang.gov.cn/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
        "sec-ch-ua": '\"Google Chrome\";v="141", \"Not?A_Brand\";v="8", \"Chromium\";v="141"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '\"macOS\"',
    }
    payload: Dict[str, Any] = {"courseId": course_id, "specialTopicId": special_topic_id}

    status_code: Union[str, int]
    payload_text: str
    parsed: Optional[Dict[str, Any]] = None
    try:
        logger.info(
            "POST %s with Access_Token len=%d, courseId=%s, specialTopicId=%s",
            url, len(access_token), course_id, special_topic_id,
        )
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=headers, json=payload)
        status_code = resp.status_code
        try:
            parsed = resp.json()
            payload_text = resp.text[:8000]
        except Exception:
            parsed = None
            payload_text = resp.text[:8000]
    except Exception as exc:
        logger.exception("course/start (sections) request failed: %s", exc)
        status_code = "error"
        payload_text = str(exc)
        parsed = None

    # Prepare task and start background study loop
    sections_list = parsed.get("data") if isinstance(parsed, dict) else None
    task_id = str(uuid.uuid4())
    course_task = CourseTask(task_id=task_id, course_id=course_id, special_topic_id=special_topic_id)
    async with TASKS_LOCK:
        TASKS[task_id] = course_task

    if isinstance(sections_list, list):
        asyncio.create_task(_run_course_study(course_task, access_token, sections_list))
    else:
        course_task.state = "error"
        course_task.message = "未获取到章节列表"

    return templates.TemplateResponse(
        "partials/course_run.html",
        {
            "request": request,
            "status_code": status_code,
            "raw": payload_text,
            "list": sections_list,
            "code": parsed.get("code") if isinstance(parsed, dict) else None,
            "task_id": task_id,
        },
    )


@app.get("/api/course/progress", response_class=HTMLResponse)
async def get_course_progress(request: Request, task_id: str) -> HTMLResponse:
    async with TASKS_LOCK:
        task = TASKS.get(task_id)
    return templates.TemplateResponse(
        "partials/course_progress.html",
        {"request": request, "task": task},
    )


@app.post("/api/course/sections", response_class=HTMLResponse)
async def get_course_sections(
    request: Request,
    access_token: str = Form(..., alias="Access_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"),
    course_id: str = Form(..., alias="courseId"),
    student_course_id: Optional[str] = Form(None, alias="studentCourseId"),
) -> HTMLResponse:
    logger = logging.getLogger("coursebot")
    url: str = f"{BASE_URL}/studentCourse/queryStudentSection"
    headers: Dict[str, str] = _browser_headers(access_token)
    payload: Dict[str, Any] = {"courseId": course_id, "specialTopicId": special_topic_id}

    status_code: Union[str, int]
    payload_text: str
    parsed: Optional[Dict[str, Any]] = None
    try:
        logger.info(
            "POST %s (sections only) token_len=%d courseId=%s specialTopicId=%s",
            url, len(access_token), course_id, special_topic_id,
        )
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=headers, json=payload)
        status_code = resp.status_code
        try:
            parsed = resp.json()
            payload_text = resp.text[:8000]
        except Exception:
            parsed = None
            payload_text = resp.text[:8000]
    except Exception as exc:
        logger.exception("course/sections request failed: %s", exc)
        status_code = "error"
        payload_text = str(exc)
        parsed = None

    return templates.TemplateResponse(
        "partials/sections.html",
        {
            "request": request,
            "status_code": status_code,
            "raw": payload_text,
            "list": parsed.get("data") if isinstance(parsed, dict) else None,
            "code": parsed.get("code") if isinstance(parsed, dict) else None,
        },
    )


@app.post("/api/course/control", response_class=HTMLResponse)
async def control_course_task(
    request: Request,
    task_id: str = Form(...),
    action: str = Form(...),  # pause|resume|cancel
) -> HTMLResponse:
    logger = logging.getLogger("coursebot")
    async with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return templates.TemplateResponse(
                "partials/course_progress.html",
                {"request": request, "task": None},
            )

        if action == "pause" and task.control_state == "running" and task.state == "running":
            task.control_state = "paused"
            task.state = "paused"
            task.message = "已暂停"
        elif action == "resume" and task.control_state == "paused":
            task.control_state = "running"
            task.state = "running"
            task.message = "继续运行"
        elif action == "cancel" and task.control_state != "cancelled" and task.state in {"running", "paused"}:
            task.control_state = "cancelled"
            task.state = "cancelled"
            task.message = "已取消"
        else:
            logger.info("Ignore control action=%s for task=%s in state=%s/%s", action, task_id, task.state, task.control_state)

    return templates.TemplateResponse(
        "partials/course_progress.html",
        {"request": request, "task": task},
    )

@app.post("/api/student/info", response_class=HTMLResponse)
async def get_student_info(
    request: Request,
    access_token: str = Form(..., alias="Access_Token"),
) -> HTMLResponse:
    logger = logging.getLogger("coursebot")
    url: str = f"{BASE_URL}/studentCourse/getByStudentId"
    headers: Dict[str, str] = {"Access_Token": access_token}

    status_code: Union[str, int]
    payload_text: str
    parsed: Optional[Dict[str, Any]] = None
    try:
        logger.info("POST %s with Access_Token len=%d", url, len(access_token))
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=headers, json={})
        status_code = resp.status_code
        try:
            parsed = resp.json()
            payload_text = resp.text[:4000]
        except Exception:
            parsed = None
            payload_text = resp.text[:4000]
    except Exception as exc:
        logger.exception("student/info request failed: %s", exc)
        status_code = "error"
        payload_text = str(exc)
        parsed = None

    return templates.TemplateResponse(
        "partials/student_info.html",
        {
            "request": request,
            "status_code": status_code,
            "raw": payload_text,
            "data": parsed.get("data") if isinstance(parsed, dict) else None,
            "code": parsed.get("code") if isinstance(parsed, dict) else None,
        },
    )


@app.post("/api/student/courses", response_class=HTMLResponse)
async def get_student_courses(
    request: Request,
    access_token: str = Form(..., alias="Access_Token"),
    special_topic_id: str = Form(..., alias="specialTopicId"),
    page_number: int = Form(1, alias="pageNumber"),
    page_size: int = Form(8, alias="pageSize"),
) -> HTMLResponse:
    logger = logging.getLogger("coursebot")
    url: str = f"{BASE_URL}/studentSpecialTopic/queryCourseByStudentId"
    headers: Dict[str, str] = {
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Access_Token": access_token,
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Origin": "https://jxjy.rst.xinjiang.gov.cn",
        "Referer": "https://jxjy.rst.xinjiang.gov.cn/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Google Chrome";v="141", "Not?A_Brand";v="8", "Chromium";v="141"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
    }
    payload: Dict[str, Any] = {
        "pageNumber": page_number,
        "pageSize": page_size,
        "queryAll": False,
        "queryParam": {
            "isNecessaryStudy": None,
            "sortRule": "A",
            "studyState": None,
            "examState": None,
            "remainExamFrequency": None,
            "specialTopicId": special_topic_id,
        },
    }

    status_code: Union[str, int]
    payload_text: str
    parsed: Optional[Dict[str, Any]] = None
    try:
        logger.info(
            "POST %s with Access_Token len=%d, specialTopicId=%s",
            url, len(access_token), special_topic_id,
        )
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, headers=headers, json=payload)
        status_code = resp.status_code
        try:
            parsed = resp.json()
            payload_text = resp.text[:6000]
        except Exception:
            parsed = None
            payload_text = resp.text[:6000]
    except Exception as exc:
        logger.exception("student/courses request failed: %s", exc)
        status_code = "error"
        payload_text = str(exc)
        parsed = None

    return templates.TemplateResponse(
        "partials/courses.html",
        {
            "request": request,
            "status_code": status_code,
            "raw": payload_text,
            "data": parsed.get("data") if isinstance(parsed, dict) else None,
            "code": parsed.get("code") if isinstance(parsed, dict) else None,
        },
    )

@app.get("/healthz")
async def healthz() -> Dict[str, str]:
    return {"status": "ok"}



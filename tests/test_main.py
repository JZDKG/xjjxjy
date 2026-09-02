import asyncio
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from starlette.requests import Request

import app.main as course_app


def response(body, status=200):
    return httpx.Response(
        status,
        json=body,
        request=httpx.Request("POST", "https://example.invalid/test"),
    )


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class CourseBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_persist = course_app._persist

        async def no_persist():
            return None

        course_app._persist = no_persist
        course_app.TASKS.clear()
        course_app.COURSE_TASKS.clear()
        course_app.BATCHES.clear()

    async def asyncTearDown(self):
        course_app._persist = self.original_persist
        course_app.TASKS.clear()
        course_app.COURSE_TASKS.clear()
        course_app.BATCHES.clear()

    async def test_expired_request_refreshes_once_then_retries(self):
        credentials = course_app.Credentials("old-access", "old-refresh")
        client = FakeClient([
            response({"status": 403, "code": 13, "message": "expired"}),
            response({"status": 200, "code": 0, "data": {"access_token": "new-access", "refresh_token": "new-refresh"}}),
            response({"status": 200, "code": 0, "data": "ok"}),
        ])
        payload = await course_app._post(client, credentials, "/studentCourse/addStudyDuration", {"courseId": "532"}, "addStudyDuration")
        self.assertEqual(payload["data"], "ok")
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(client.calls[1][0], course_app.REFRESH_TOKEN_URL)
        self.assertEqual(client.calls[1][1]["data"], {"refresh_token": "old-refresh"})
        self.assertEqual(client.calls[2][1]["headers"]["Access_Token"], "new-access")

    async def test_same_course_is_reserved_once(self):
        first, first_started = await course_app._reserve("532", "topic", "student-course", "access", "refresh")
        second, second_started = await course_app._reserve("532", "topic", "student-course", "access", "refresh")
        self.assertTrue(first_started)
        self.assertFalse(second_started)
        self.assertIs(first, second)

    async def test_manual_resume_keeps_existing_refresh_token_when_form_is_empty(self):
        task, _ = await course_app._reserve("532", "topic", "student-course", "access", "refresh-1")
        task.state = task.control_state = "token_expired"
        resumed, started = await course_app._reserve("532", "topic", "student-course", "new-access", None)
        self.assertTrue(started)
        self.assertIs(task, resumed)
        self.assertEqual(resumed.refresh_token, "refresh-1")

    async def test_snapshot_never_contains_credentials(self):
        task = course_app.CourseTask("task", "532", "topic", "student-course", "access-secret", "refresh-secret")
        serialized = str(task.snapshot())
        self.assertNotIn("access-secret", serialized)
        self.assertNotIn("refresh-secret", serialized)

    async def test_batch_snapshot_never_contains_credentials(self):
        batch = course_app.BatchTask(
            "batch", "topic", "access-secret", "refresh-secret",
            [course_app.CourseQueueItem("532", "student-course", "课程")],
        )
        serialized = str(batch.snapshot())
        self.assertNotIn("access-secret", serialized)
        self.assertNotIn("refresh-secret", serialized)

    async def test_query_all_courses_keeps_server_order_across_pages(self):
        credentials = course_app.Credentials("access", "refresh")
        client = FakeClient([
            response({"status": 200, "code": 0, "data": {"totalPages": 2, "content": [{"courseId": "532", "studentCourseId": "s-532", "courseName": "第一门"}]}}),
            response({"status": 200, "code": 0, "data": {"content": [{"courseId": "531", "studentCourseId": "s-531", "courseName": "第二门"}]}}),
        ])
        queue = await course_app._query_all_courses(client, credentials, "topic")
        self.assertEqual([item.course_id for item in queue], ["532", "531"])
        self.assertTrue(client.calls[0][1]["json"]["queryAll"])
        self.assertEqual(client.calls[1][1]["json"]["pageNumber"], 2)

    async def test_batch_runner_starts_courses_strictly_in_order(self):
        started = []
        original_reserve = course_app._reserve
        original_query_sections = course_app._query_sections
        original_start_runner = course_app._start_runner

        async def reserve(course_id, topic_id, student_course_id, access, refresh, batch_id=None):
            return course_app.CourseTask(f"task-{course_id}", course_id, topic_id, student_course_id, access, refresh, batch_id), True

        async def query_sections(client, credentials, course_id, topic_id):
            return {"status": 200, "code": 0}, [{"sectionDirectoryInfo": {"sectionId": "1", "sectionName": "章节", "sectionDuration": 1}}]

        async def start_runner(task, sections):
            started.append(task.course_id)
            task.state = task.control_state = "running"

            async def finish():
                task.state = task.control_state = "done"

            task.runner = asyncio.create_task(finish())

        course_app._reserve = reserve
        course_app._query_sections = query_sections
        course_app._start_runner = start_runner
        try:
            batch = course_app.BatchTask(
                "batch", "topic", "access", "refresh",
                [course_app.CourseQueueItem("532", "s-532", "第一门"), course_app.CourseQueueItem("531", "s-531", "第二门")],
            )
            batch.state = batch.control_state = "running"
            await course_app._run_batch(batch, batch.generation)
        finally:
            course_app._reserve = original_reserve
            course_app._query_sections = original_query_sections
            course_app._start_runner = original_start_runner
        self.assertEqual(started, ["532", "531"])
        self.assertEqual([item.state for item in batch.courses], ["done", "done"])
        self.assertEqual(batch.state, "done")

    async def test_unload_keeps_an_explicitly_paused_task_paused(self):
        task = course_app.CourseTask("task", "532", "topic", "student-course", "access", "refresh")
        task.state = task.control_state = "paused"
        course_app.TASKS[task.task_id] = task
        request = Request({"type": "http", "method": "POST", "path": "/api/course/lifecycle", "headers": []})
        await course_app.course_lifecycle(request, task_id=task.task_id, action="unload")
        self.assertEqual(task.state, "paused")


class LocalSecurityTests(unittest.TestCase):
    def test_page_uses_only_local_frontend_runtime(self):
        with TestClient(course_app.app) as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertIn('/static/js/app.js', response.text)
            self.assertNotIn("cdn.tailwindcss", response.text)
            self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])

    def test_removed_generic_proxy_endpoint_is_not_available(self):
        with TestClient(course_app.app) as client:
            self.assertEqual(client.post("/api/request").status_code, 404)

    def test_course_list_exposes_the_sequential_batch_action(self):
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
        response = course_app._render(
            "partials/courses.html",
            {
                "request": request, "status_code": 200, "code": 0, "raw": "",
                "data": {"content": [{"courseId": "532", "studentCourseId": "s-532", "courseName": "课程", "period": 1, "studySchedule": 0}], "number": 0, "totalPages": 1, "numberOfElements": 1, "totalElements": 1},
            },
        )
        self.assertIn("/api/batch/start", response.body.decode("utf-8"))

    def test_backgrounding_the_page_does_not_pause_a_task(self):
        client_script = (Path(__file__).resolve().parents[1] / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("visibilitychange", client_script)
        self.assertIn('window.addEventListener("beforeunload"', client_script)

import threading
import webbrowser
import time
import os
from typing import Optional

import uvicorn
from app.main import app


def open_browser_later(url: str, delay: float = 1.0) -> None:
    def _opener() -> None:
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    t = threading.Thread(target=_opener, daemon=True)
    t.start()


def main() -> None:
    host = os.environ.get("COURSEBOT_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("CourseBot 只允许监听本机地址")
    port_str: Optional[str] = os.environ.get("COURSEBOT_PORT")
    port = int(port_str) if port_str and port_str.isdigit() else 8000
    url = f"http://{host}:{port}"
    open_browser_later(url)
    uvicorn.run(app, host=host, port=port, reload=False, log_level="info")


if __name__ == "__main__":
    main()



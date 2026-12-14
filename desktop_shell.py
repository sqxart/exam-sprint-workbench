"""供源码直跑及 PyInstaller 打包使用的 CourseHub 入口。"""

from backend.app.desktop_shell import main


if __name__ == "__main__":
    raise SystemExit(main())

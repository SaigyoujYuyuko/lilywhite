"""全局异常处理器发现、签名校验、DI 和真实 HTTP 映射测试。"""

from pathlib import Path

import pytest
from litestar import Request, Response
from litestar.testing import TestClient

from lilywhite import LilyWhiteApplication, exception_handler
from lilywhite.config import AppProperties
from lilywhite.http.result import not_found
from lilywhite.logger import logger


class ExpectedError(Exception):
    """签名校验使用的预期异常。"""


class OtherError(Exception):
    """与装饰器声明不一致的异常。"""


def _write_package(tmp_path: Path, package_name: str, files: dict[str, str]) -> None:
    """创建可静态发现和导入的临时业务包。"""
    root = tmp_path / package_name
    for relative_path, content in files.items():
        source = root / relative_path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(content, encoding="utf-8")


def test_function_and_di_class_handlers_map_real_http_exceptions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立函数和处理器组应自动发现，并通过 Litestar 返回业务响应。"""
    package = "exception_handler_app"
    _write_package(
        tmp_path,
        package,
        {
            "__init__.py": '"""异常处理示例。"""\n',
            "errors.py": (
                "class MissingGreetingError(Exception):\n"
                "    pass\n"
                "class InvalidGreetingError(Exception):\n"
                "    pass\n"
            ),
            "messages.py": (
                "from lilywhite import service\n"
                "@service\n"
                "class ErrorMessages:\n"
                "    def invalid(self, error: Exception) -> str:\n"
                '        return f"DI: {error}"\n'
            ),
            "handlers.py": (
                "from litestar import Request, Response\n"
                "from lilywhite import exception_handler\n"
                "from lilywhite.http.result import bad_request, not_found\n"
                "from .errors import InvalidGreetingError, MissingGreetingError\n"
                "from .messages import ErrorMessages\n"
                "@exception_handler(MissingGreetingError)\n"
                "def missing(req: Request, problem: MissingGreetingError) -> Response[object]:\n"
                '    return not_found(code="missing", message=str(problem))\n'
                "@exception_handler\n"
                "class BusinessExceptionHandlers:\n"
                "    def __init__(self, messages: ErrorMessages) -> None:\n"
                "        self.messages = messages\n"
                "    def invalid(self, req: Request, problem: InvalidGreetingError) -> Response[object]:\n"
                '        return bad_request(code="invalid", message=self.messages.invalid(problem))\n'
                "    def _helper(self) -> None:\n"
                "        pass\n"
            ),
            "routes.py": (
                "from litestar import Controller, get\n"
                "from lilywhite import controller\n"
                "from .errors import InvalidGreetingError, MissingGreetingError\n"
                '@controller("/errors")\n'
                "class ErrorController(Controller):\n"
                '    @get("/missing")\n'
                "    async def missing(self) -> None:\n"
                '        raise MissingGreetingError("Lily is not here")\n'
                '    @get("/invalid")\n'
                "    async def invalid(self) -> None:\n"
                '        raise InvalidGreetingError("bad greeting")\n'
            ),
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    application = LilyWhiteApplication(
        AppProperties(),
        business_package=package,
        controller_packages=(),
    ).create_app()

    with TestClient(application) as client:
        missing = client.get("/errors/missing")
        invalid = client.get("/errors/invalid")

    assert missing.status_code == 404
    assert missing.json() == {"code": "missing", "message": "Lily is not here"}
    assert invalid.status_code == 400
    assert invalid.json() == {"code": "invalid", "message": "DI: bad greeting"}


def test_unhandled_http_exception_returns_500_and_logs_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未处理业务异常应保留 500 响应，同时输出完整堆栈而非只有状态码。"""
    package = "unhandled_exception_logging_app"
    _write_package(
        tmp_path,
        package,
        {
            "__init__.py": '"""未处理异常日志示例。"""\n',
            "routes.py": (
                "from litestar import Controller, get\n"
                "from lilywhite import controller\n"
                '@controller("/errors")\n'
                "class UnhandledErrorController(Controller):\n"
                '    @get("/unhandled")\n'
                "    async def unhandled(self) -> None:\n"
                '        raise ValueError("broken greeting")\n'
            ),
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    application = LilyWhiteApplication(
        AppProperties(),
        business_package=package,
        controller_packages=(),
    ).create_app()
    logs: list[str] = []
    sink_id = logger.add(logs.append, level="ERROR", backtrace=True, diagnose=False)
    try:
        with TestClient(application) as client:
            response = client.get("/errors/unhandled")
    finally:
        logger.remove(sink_id)

    assert response.status_code == 500
    assert response.json() == {"status_code": 500, "detail": "Internal Server Error"}
    rendered = "".join(logs)
    assert "unhandled http exception method=GET path=/errors/unhandled" in rendered
    assert "Traceback (most recent call last)" in rendered
    assert "ValueError: broken greeting" in rendered


def test_custom_500_handler_is_not_shadowed_by_default_exception_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义 500 handler 应优先于默认日志兜底，不被 Exception 类型匹配截获。"""
    package = "custom_500_handler_app"
    _write_package(
        tmp_path,
        package,
        {
            "__init__.py": '"""自定义 500 响应示例。"""\n',
            "routes.py": (
                "from litestar import Controller, get\n"
                "from litestar.exceptions import HTTPException\n"
                "from lilywhite import controller\n"
                '@controller("/errors")\n'
                "class Custom500Controller(Controller):\n"
                '    @get("/custom")\n'
                "    async def custom(self) -> None:\n"
                '        raise HTTPException(status_code=500, detail="custom failure")\n'
            ),
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    def custom_500(request: Request, error: Exception) -> Response[object]:
        return Response({"code": "custom_500"}, status_code=500)

    application = LilyWhiteApplication(
        AppProperties(),
        business_package=package,
        controller_packages=(),
        exception_handlers={500: custom_500},
    ).create_app()

    with TestClient(application) as client:
        response = client.get("/errors/custom")

    assert response.status_code == 500
    assert response.json() == {"code": "custom_500"}


def test_function_handler_requires_request_annotation() -> None:
    """第一个参数名可以自定义，但必须注解为 Request。"""
    with pytest.raises(TypeError, match="必须注解为 Request"):

        @exception_handler(ExpectedError)
        def invalid(request: str, error: ExpectedError) -> Response[object]:
            return not_found(message=str(error))


def test_function_handler_error_annotation_must_match_decorator() -> None:
    """函数异常注解必须与装饰器显式声明的类型完全一致。"""
    with pytest.raises(TypeError, match="必须与装饰器异常类型一致"):

        @exception_handler(ExpectedError)
        def invalid(request: Request, error: OtherError) -> Response[object]:
            return not_found(message=str(error))


def test_function_handler_requires_response_return_annotation() -> None:
    """缺少 Response 返回注解时在注册阶段失败。"""
    with pytest.raises(TypeError, match="必须注解返回 Response"):

        @exception_handler(ExpectedError)
        def invalid(request: Request, error: ExpectedError) -> None:
            return None


def test_function_handler_must_be_synchronous() -> None:
    """Litestar 异常处理器不能返回协程对象。"""
    with pytest.raises(TypeError, match="必须是同步函数"):

        @exception_handler(ExpectedError)
        async def invalid(request: Request, error: ExpectedError) -> Response[object]:
            return not_found(message=str(error))


def test_class_handler_requires_exception_annotation() -> None:
    """处理器组从异常参数注解确定映射，不能靠方法名猜测。"""
    with pytest.raises(TypeError, match="必须注解为 Exception 子类"):

        @exception_handler
        class InvalidHandlers:
            def invalid(self, request: Request, error: str) -> Response[object]:
                return not_found(message=error)


def test_duplicate_exception_mapping_fails_during_application_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一业务包的同一异常不能由多个处理器争抢。"""
    package = "duplicate_exception_handler_app"
    _write_package(
        tmp_path,
        package,
        {
            "__init__.py": '"""重复异常处理示例。"""\n',
            "handlers.py": (
                "from litestar import Request, Response\n"
                "from lilywhite import exception_handler\n"
                "from lilywhite.http.result import not_found\n"
                "class DuplicateError(Exception):\n"
                "    pass\n"
                "@exception_handler(DuplicateError)\n"
                "def first(request: Request, error: DuplicateError) -> Response[object]:\n"
                "    return not_found()\n"
                "@exception_handler(DuplicateError)\n"
                "def second(request: Request, error: DuplicateError) -> Response[object]:\n"
                "    return not_found()\n"
            ),
        },
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(ValueError, match="存在多个处理器"):
        LilyWhiteApplication(AppProperties(), business_package=package, controller_packages=())

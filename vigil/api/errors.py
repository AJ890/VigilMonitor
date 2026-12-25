"""Every error leaves the API as {"detail": "a sentence a person can act on"}."""
from __future__ import annotations

import logging
from typing import Any, TypeVar

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)

_LISTS = {"zones": "zone", "channels": "channel", "points": "point"}  # so that index 0 reads "zone 1"


def invalid(sentence: str) -> HTTPException:
    return HTTPException(422, sentence)


def not_found(what: str) -> HTTPException:
    return HTTPException(404, f"{what} does not exist. It may have been deleted.")


def as_sentence(text: Any) -> str:
    text = str(text).strip() or "Something went wrong"
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?" else text + "."


def _field(loc: tuple[Any, ...]) -> str:
    words: list[str] = []
    for part in loc:
        if isinstance(part, int):
            if words:
                words[-1] = f"{_LISTS.get(words[-1], words[-1])} {part + 1}"
        elif part not in ("body", "query", "path"):
            words.append(str(part).replace("_", " "))
    name = " ".join(words) or "the request"
    return name[0].upper() + name[1:]


def explain(errors: list[dict[str, Any]]) -> str:
    """Turn the first of pydantic's errors into one sentence."""
    e = errors[0]
    kind, ctx, name = e["type"], e.get("ctx", {}), _field(tuple(e["loc"]))
    if kind == "value_error":
        return f"{name}: {as_sentence(ctx.get('error', e['msg']))}" if e["loc"] else as_sentence(ctx.get("error", e["msg"]))
    if kind == "json_invalid":
        return "The request is not valid JSON."
    if kind == "missing":
        return f"{name} is required."
    if kind == "extra_forbidden":
        return f"{name} is not a known setting."
    if kind == "string_too_short":
        n = ctx["min_length"]
        return f"{name} cannot be empty." if n == 1 else f"{name} must have at least {n} characters."
    if kind == "string_too_long":
        return f"{name} must have at most {ctx['max_length']} characters."
    if kind == "too_long":
        return f"{name} can have at most {ctx['max_length']} entries."
    if kind in ("greater_than_equal", "greater_than"):
        return f"{name} must be {'at least' if kind.endswith('equal') else 'more than'} {next(iter(ctx.values()))}."
    if kind in ("less_than_equal", "less_than"):
        return f"{name} must be {'at most' if kind.endswith('equal') else 'less than'} {next(iter(ctx.values()))}."
    if kind == "literal_error":
        return f"{name} must be {ctx['expected']}."
    if kind.startswith(("int_", "float_", "finite_")):
        return f"{name} must be a {'whole ' if kind.startswith('int_') else ''}number."
    if kind.startswith("bool_"):
        return f"{name} must be true or false."
    if kind == "string_pattern_mismatch":
        return f"{name} has characters that are not allowed."
    return f"{name}: {as_sentence(e['msg'])}"


def parse(model: type[M], data: Any) -> M:
    """Validate stored-configuration input; failures become a 422 with one plain sentence."""
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise invalid(explain(e.errors())) from None


def install(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": explain(list(exc.errors()))}, 422)

    @app.exception_handler(Exception)  # starlette logs the traceback itself
    async def _crash(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Something went wrong on the server. Its log has the details."}, 500)

"""列表接口分页参数与统一应用方式。

v1.0 的所有列表接口都是全量返回，数据量上来后既慢又容易打爆内存。
这里给列表接口加上 limit / offset（默认 200，单页上限 500）。

刻意保持"返回数组"的响应结构不变：老前端不改一行代码也能继续工作，
只是单页最多拿到 DEFAULT_PAGE_SIZE 条。是否还有下一页通过响应头
X-Has-More 告知（多取一条判断，不额外发 count 查询）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence, TypeVar

from fastapi import Query, Response
from sqlalchemy import Select

DEFAULT_PAGE_SIZE = 200
MAX_PAGE_SIZE = 500

T = TypeVar("T")


@dataclass(frozen=True)
class Page:
    limit: int
    offset: int


def pagination(
    limit: int = Query(
        default=DEFAULT_PAGE_SIZE,
        ge=1,
        le=MAX_PAGE_SIZE,
        description="单页条数，默认 200，上限 500",
    ),
    offset: int = Query(default=0, ge=0, description="跳过的条数"),
) -> Page:
    """列表接口通用的分页依赖。"""

    return Page(limit=limit, offset=offset)


def apply_page(statement: Select, page: Page) -> Select:
    """给查询语句套上分页。

    故意多取一条：用来判断"还有没有下一页"，避免额外发一次 count 查询。
    """

    return statement.limit(page.limit + 1).offset(page.offset)


def finish_page(rows: Sequence[T], page: Page, response: Response) -> list[T]:
    """裁掉多取的那一条，并把分页信息写进响应头。"""

    items = list(rows)
    has_more = len(items) > page.limit
    response.headers["X-Has-More"] = "true" if has_more else "false"
    response.headers["X-Page-Limit"] = str(page.limit)
    response.headers["X-Page-Offset"] = str(page.offset)
    return items[: page.limit]

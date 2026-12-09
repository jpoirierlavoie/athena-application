"""Tests for pagination helpers (legacy slicing + cursor mode)."""

from datetime import datetime, timezone

from pagination import (
    JUMP_PAGES,
    MAX_PAGE,
    MAX_TRAIL,
    PAGE_SIZE,
    cursor_pagination,
    decode_cursor,
    encode_cursor,
    keyset_page,
    paginate,
    parse_trail,
    resolve_page,
    total_pages_of,
)



def test_paginate_slices_and_flags():
    items = list(range(40))
    page_items, ctx = paginate(items, page=2, page_size=15)
    assert page_items == list(range(15, 30))
    assert ctx["mode"] == "page"
    assert ctx["has_prev"] is True
    assert ctx["has_next"] is True


def test_paginate_clamps_page_to_one():
    page_items, ctx = paginate([1, 2, 3], page=-5, page_size=2)
    assert page_items == [1, 2]
    assert ctx["page"] == 1
    assert ctx["has_prev"] is False



def test_cursor_roundtrip_plain_values():
    values = ["2025-001", "abc-123"]
    assert decode_cursor(encode_cursor(values)) == values


def test_cursor_roundtrip_datetime_preserves_tz():
    dt = datetime(2026, 6, 11, 14, 30, tzinfo=timezone.utc)
    out = decode_cursor(encode_cursor([dt, "id-1"]))
    assert out == [dt, "id-1"]
    assert out[0].tzinfo is not None


def test_decode_cursor_rejects_garbage():
    assert decode_cursor(None) is None
    assert decode_cursor("") is None
    assert decode_cursor("not!!valid@@base64") is None
    assert decode_cursor("Zm9v") is None


def test_cursor_token_is_urlsafe():
    dt = datetime(2026, 1, 1, tzinfo=timezone.utc)
    token = encode_cursor([dt, "x/y+z"])
    assert all(c not in token for c in "+/="), token



def test_parse_trail_empty_and_bounded():
    assert parse_trail(None) == []
    assert parse_trail("") == []
    long = ",".join(f"c{i}" for i in range(MAX_TRAIL + 10))
    assert len(parse_trail(long)) == MAX_TRAIL


def test_cursor_pagination_first_page():
    ctx = cursor_pagination(
        cursor=None, trail=[], next_cursor="c1", url="/x", target="#rows"
    )
    assert ctx["mode"] == "cursor"
    assert ctx["page"] == 1
    assert ctx["has_prev"] is False
    assert ctx["has_next"] is True
    assert ctx["next_cursor"] == "c1"
    assert ctx["next_trail"] == ""


def test_cursor_pagination_forward_then_back():
    ctx = cursor_pagination(
        cursor="c2", trail=["c1"], next_cursor="c3", url="/x", target="#rows"
    )
    assert ctx["page"] == 3
    assert ctx["next_cursor"] == "c3"
    assert ctx["next_trail"] == "c1,c2"
    assert ctx["prev_cursor"] == "c1"
    assert ctx["prev_trail"] == ""
    assert ctx["has_prev"] is True


def test_cursor_pagination_last_page():
    ctx = cursor_pagination(
        cursor="c5", trail=["c1", "c2"], next_cursor=None, url="/x", target="#rows"
    )
    assert ctx["has_next"] is False
    assert ctx["next_cursor"] == ""



def _rows(*specs):
    return [{"date": d, "id": i} for d, i in specs]


_KEY = lambda r: (r["date"], r["id"])          # noqa: E731


def _walk(rows, limit, *, mutate=None):
    """Paginate to completion and return ordered served ids."""
    served, cursor, guard = [], None, 0
    while True:
        guard += 1
        assert guard < 50, "pagination did not terminate"
        page, cursor, _ = keyset_page(rows, _KEY, cursor, limit)
        served.extend(r["id"] for r in page)
        if cursor is None:
            return served
        if mutate:
            mutate(rows)
            mutate = None


def test_keyset_page_walks_everything_once():
    rows = _rows(*[(f"2026-07-{d:02d}", f"id{d:02d}") for d in range(1, 32)])
    served = _walk(rows, 7)
    assert len(served) == 31
    assert len(set(served)) == 31
    assert set(served) == {r["id"] for r in rows}


def test_keyset_page_orders_descending_by_default():
    rows = _rows(("2026-07-01", "a"), ("2026-07-03", "c"), ("2026-07-02", "b"))
    page, _, _ = keyset_page(rows, _KEY, None, 3)
    assert [r["id"] for r in page] == ["c", "b", "a"]


def test_insertion_between_pages_neither_skips_nor_repeats():
    """Mid-walk insertions neither skip nor duplicate rows."""
    rows = _rows(*[(f"2026-07-{d:02d}", f"id{d:02d}") for d in range(1, 21)])

    def _insert(current):
        current.append({"date": "2026-07-15", "id": "NEW"})

    served = _walk(rows, 6, mutate=_insert)
    assert len(served) == len(set(served)), "a row was served twice"
    assert {f"id{d:02d}" for d in range(1, 21)} <= set(served)


def test_ties_are_broken_by_the_id_component():
    """Include row id in keyset cursor to break same-date ties deterministically."""
    rows = _rows(("2026-07-10", "a"), ("2026-07-10", "b"), ("2026-07-10", "c"),
                 ("2026-07-10", "d"))
    served = _walk(rows, 2)
    assert served == ["d", "c", "b", "a"]
    assert len(set(served)) == 4


def test_next_cursor_is_minted_from_the_last_returned_row():
    """Mint next_cursor from the last returned row rather than the materialized window."""
    rows = _rows(("2026-07-03", "c"), ("2026-07-02", "b"), ("2026-07-01", "a"))
    page, cursor, has_more = keyset_page(rows, _KEY, None, 1)
    assert [r["id"] for r in page] == ["c"]
    assert has_more is True
    assert cursor == ["2026-07-03", "c"]
    page2, _, _ = keyset_page(rows, _KEY, cursor, 1)
    assert [r["id"] for r in page2] == ["b"]


def test_last_page_reports_no_cursor():
    rows = _rows(("2026-07-02", "b"), ("2026-07-01", "a"))
    page, cursor, has_more = keyset_page(rows, _KEY, None, 5)
    assert len(page) == 2
    assert cursor is None and has_more is False


def test_empty_input_and_cursor_past_the_end():
    assert keyset_page([], _KEY, None, 10) == ([], None, False)
    rows = _rows(("2026-07-01", "a"))
    page, cursor, has_more = keyset_page(rows, _KEY, ["2026-01-01", "a"], 10)
    assert page == [] and cursor is None and has_more is False


def test_a_foreign_cursor_degrades_to_page_one_and_never_crashes():
    """Foreign or mismatched cursors degrade cleanly to page 1."""
    rows = _rows(("2026-07-02", "b"), ("2026-07-01", "a"))
    page, _, _ = keyset_page(rows, _KEY, [12345], 10)
    assert [r["id"] for r in page] == ["b", "a"]
    page, _, _ = keyset_page(rows, _KEY, ["x", "y", "z"], 10)
    assert len(page) == 2


def test_zero_limit_is_not_a_silent_empty_last_page():
    rows = _rows(("2026-07-01", "a"))
    page, cursor, has_more = keyset_page(rows, _KEY, None, 0)
    assert page == [] and cursor is None and has_more is True


def test_scalar_keys_work_like_single_element_tuples():
    rows = [{"sequence": n} for n in (3, 1, 2)]
    page, cursor, _ = keyset_page(rows, lambda r: r["sequence"], None, 2)
    assert [r["sequence"] for r in page] == [3, 2]
    assert cursor == [2]
    page2, _, _ = keyset_page(rows, lambda r: r["sequence"], cursor, 2)
    assert [r["sequence"] for r in page2] == [1]


def test_ascending_mode_walks_the_other_way():
    rows = _rows(("2026-07-03", "c"), ("2026-07-01", "a"), ("2026-07-02", "b"))
    page, cursor, _ = keyset_page(rows, _KEY, None, 2, descending=False)
    assert [r["id"] for r in page] == ["a", "b"]
    page2, _, _ = keyset_page(rows, _KEY, cursor, 2, descending=False)
    assert [r["id"] for r in page2] == ["c"]


def test_cursor_round_trips_through_the_opaque_token():
    """Datetimes survive opaque cursor token round-trips."""
    rows = [
        {"date": datetime(2026, 7, d, tzinfo=timezone.utc), "id": f"id{d}"}
        for d in (1, 2, 3)
    ]
    key = lambda r: (r["date"], r["id"])       # noqa: E731
    page, cursor, _ = keyset_page(rows, key, None, 1)
    token = encode_cursor(cursor)
    page2, _, _ = keyset_page(rows, key, decode_cursor(token), 1)
    assert page[0]["id"] == "id3"
    assert page2[0]["id"] == "id2"



def test_total_pages_of_distinguishes_unknown_from_empty():
    """Un compte en échec (None) ne vaut jamais 0 page ; un ensemble vide vaut 1 page."""
    assert total_pages_of(None) is None
    assert total_pages_of(0) == 1
    assert total_pages_of(1) == 1
    assert total_pages_of(PAGE_SIZE) == 1
    assert total_pages_of(PAGE_SIZE + 1) == 2


def test_cursor_pagination_honours_an_explicit_page_past_max_trail():
    """Conserver le numéro de page explicite au-delà de MAX_TRAIL."""
    trail = [f"c{i}" for i in range(MAX_TRAIL)]
    ctx = cursor_pagination(cursor="cX", trail=trail, next_cursor="cY",
                            url="/x", target="#r", page=25)
    assert ctx["page"] == 25
    assert ctx["page_exact"] is True
    vieux = cursor_pagination(cursor="cX", trail=trail, next_cursor="cY",
                              url="/x", target="#r")
    assert vieux["page"] == MAX_TRAIL + 2
    assert vieux["page_exact"] is False


def test_cursor_pagination_never_clamps_the_label_to_a_stale_total():
    """Ne jamais écrêter le libellé de page courante sur un total périmé."""
    ctx = cursor_pagination(cursor="c1", trail=["c0"], next_cursor="c2",
                            url="/x", target="#r", page=7, total=45)
    assert ctx["page"] == 7
    assert ctx["next_page"] == 8
    assert ctx["has_next"] is True


def test_cursor_pagination_has_prev_after_a_jump_emptied_the_trail():
    """Offrir « Précédent » par déplacement absolu après un saut vidant la traîne."""
    ctx = cursor_pagination(cursor=None, trail=[], next_cursor="c9",
                            url="/x", target="#r", page=40, total=900)
    assert ctx["has_prev"] is True
    assert ctx["prev_page"] == 39
    assert ctx["prev_cursor"] == ""


def test_a_missing_total_hides_every_jump_control():
    """Masquer les contrôles de saut quand le total est absent (évite les offsets non bornés)."""
    ctx = cursor_pagination(cursor="c1", trail=["c0"], next_cursor="c2",
                            url="/x", target="#r", page=7, total=None)
    assert ctx["has_total"] is False
    assert ctx["total_pages"] is None
    assert ctx["show_end"] is False
    assert ctx["show_jump"] is False
    assert ctx["jump_next_page"] is None
    profond = cursor_pagination(cursor="c1", trail=["c0"], next_cursor="c2",
                                url="/x", target="#r", page=15, total=None)
    assert profond["jump_prev_page"] is None
    assert profond["show_jump"] is False
    assert profond["show_first"] is True
    assert profond["first_possible"] is True
    assert profond["last_possible"] is False
    assert profond["jump_possible"] is False
    assert ctx["first_possible"] is True
    vide = cursor_pagination(cursor=None, trail=[], next_cursor=None,
                             url="/x", target="#r", page=1, total=0)
    assert vide["has_total"] is True and vide["total_pages"] == 1


def test_resolve_page_refuses_an_offset_read_without_a_total():
    """Refuser un offset non borné quand le total est inconnu."""
    assert resolve_page(40, None, has_cursor=False) == (1, 0)
    assert resolve_page(None, None, has_cursor=False) == (1, 0)


def test_resolve_page_clamps_and_never_offsets_a_cursor_read():
    assert resolve_page(999, 5, has_cursor=False) == (5, 4 * PAGE_SIZE)
    assert resolve_page(3, 78, has_cursor=False) == (3, 2 * PAGE_SIZE)
    assert resolve_page(7, 3, has_cursor=True) == (7, 0)
    assert resolve_page(999999, 100000, has_cursor=False)[0] == MAX_PAGE
    assert resolve_page(-3, 9, has_cursor=False) == (1, 0)
    assert resolve_page(None, 9, has_cursor=False) == (1, 0)


def test_jump_and_end_never_duplicate_their_neighbours():
    def nav(page, total_pages):
        return cursor_pagination(cursor="c", trail=[], next_cursor="c2",
                                 url="/x", target="#r", page=page,
                                 total=total_pages * PAGE_SIZE)
    assert nav(5, 12)["jump_prev_page"] is None
    assert nav(5, 12)["jump_next_page"] is None
    milieu = nav(15, 40)
    assert (milieu["jump_prev_page"], milieu["jump_next_page"]) == (5, 25)
    assert nav(5, 12)["jump_possible"] is True
    assert nav(5, 11)["jump_possible"] is False
    assert nav(2, 40)["show_first"] is False and nav(3, 40)["show_first"] is True
    assert nav(39, 40)["show_end"] is False and nav(38, 40)["show_end"] is True


def test_paginate_clamps_a_page_beyond_the_total():
    items, ctx = paginate(list(range(40)), page=99, page_size=15)
    assert ctx["page"] == 3
    assert items == list(range(30, 40))
    assert ctx["has_next"] is False


def test_paginate_now_surfaces_the_total_it_always_had():
    _, ctx = paginate(list(range(40)), page=1, page_size=15)
    assert ctx["total"] == 40
    assert ctx["total_pages"] == 3
    assert ctx["has_total"] is True
    assert ctx["page_exact"] is True


def test_the_per_list_capability_flags_are_tight_at_both_bounds():
    """Vérifier les bornes exactes de chaque drapeau d'affichage des contrôles."""
    def nav(page, pages):
        return cursor_pagination(cursor="c", trail=[], next_cursor="c2",
                                 url="/x", target="#r", page=page,
                                 total=pages * PAGE_SIZE)

    for page in (1, 2):
        assert nav(page, 2)["first_possible"] is False, page
        assert nav(page, 2)["last_possible"] is False, page
    assert nav(1, 3)["first_possible"] is True
    assert nav(1, 3)["last_possible"] is True
    assert nav(3, 3)["show_first"] is True and nav(1, 3)["show_end"] is True

    assert nav(1, JUMP_PAGES + 1)["jump_possible"] is False
    assert nav(1, JUMP_PAGES + 2)["jump_possible"] is True
    assert nav(JUMP_PAGES + 2, JUMP_PAGES + 2)["jump_prev_page"] == 2
    assert nav(1, JUMP_PAGES + 2)["jump_next_page"] == JUMP_PAGES + 1


def test_a_page_past_a_stale_total_is_never_offered_a_backward_leap():
    """Aucun saut arrière absolu n'est offert lorsque page dépasse un total périmé."""
    def nav(page, pages):
        return cursor_pagination(cursor="c", trail=["c0"], next_cursor="c2",
                                 url="/x", target="#r", page=page,
                                 total=pages * PAGE_SIZE)

    assert nav(40, 3)["jump_prev_page"] is None
    assert nav(12, 11)["jump_prev_page"] is None
    assert resolve_page(30, 3, has_cursor=False) == (3, 2 * PAGE_SIZE)
    assert nav(40, 3)["page"] == 40
    assert nav(40, 3)["show_first"] is True
    assert nav(40, 3)["first_possible"] is True

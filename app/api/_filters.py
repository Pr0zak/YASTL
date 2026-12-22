"""SQL filter clauses shared by the model listing, search and smart collections.

Each helper returns ``(sql, params)`` for one ``WHERE`` clause on the ``models``
table aliased as ``m``, or ``None`` when the filter is not set.
"""

from __future__ import annotations


def parse_id_list(raw: str | None) -> list[int]:
    """Parse a comma-separated list of integer ids, skipping anything else."""
    ids: list[int] = []
    if not raw:
        return ids
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.append(int(part))
    return ids


def category_clause(
    category_ids: list[int] | None, category_names: list[str] | None
) -> tuple[str, list] | None:
    """Match models in ANY of the given categories.

    Ids are preferred. Category names are not unique (the scanner's
    "<zip stem>_files" convention alone makes "files" exist as dozens of
    separate rows), so a name filter unions every branch that happens to share
    a label. Matching on ids and expanding the subtree in SQL also reaches
    categories deeper than the sidebar can render. Names are still accepted so
    older saved searches and shared links keep working.
    """
    if category_ids:
        placeholders = ", ".join("?" for _ in category_ids)
        return (
            f"""m.id IN (
                WITH RECURSIVE subtree(id) AS (
                    SELECT id FROM categories WHERE id IN ({placeholders})
                    UNION
                    SELECT c.id FROM categories c
                    JOIN subtree s ON c.parent_id = s.id
                )
                SELECT mc.model_id FROM model_categories mc
                JOIN subtree ON subtree.id = mc.category_id
            )""",
            list(category_ids),
        )
    if category_names:
        placeholders = ", ".join("?" for _ in category_names)
        return (
            f"""m.id IN (
                SELECT mc.model_id FROM model_categories mc
                JOIN categories c ON c.id = mc.category_id
                WHERE c.name IN ({placeholders})
            )""",
            list(category_names),
        )
    return None


_DATE_RANGE_DAYS = {"last_7d": 7, "last_30d": 30, "last_90d": 90, "last_365d": 365}


def model_filter_clauses(
    *,
    format: str | None = None,
    tags: list[str] | None = None,
    tag_match: str = "and",
    category_ids: list[int] | None = None,
    categories: list[str] | None = None,
    library_id: int | None = None,
    favorites_only: bool = False,
    duplicates_only: bool = False,
    size_min: int | None = None,
    size_max: int | None = None,
    date_range: str | None = None,
) -> tuple[list[str], list]:
    """WHERE clauses for every model filter the library, search and smart
    collections share. Status is left to the caller.

    One builder for all three keeps them from drifting apart: smart
    collections used to be applied by copying their rules into the
    client's filters, which had no size or date filter, so those rules
    were silently ignored.
    """
    where: list[str] = []
    params: list = []

    if format:
        where.append("LOWER(m.file_format) = ?")
        params.append(format.lower())

    if tags:
        # Tag names ignore case. A repeated name would raise the number of
        # matches required below past what any model can reach.
        tags = list({t.lower(): t for t in tags}.values())
        placeholders = ", ".join("?" for _ in tags)
        if tag_match == "or":
            where.append(
                f"""m.id IN (
                    SELECT mt.model_id FROM model_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE t.name IN ({placeholders})
                )"""
            )
            params.extend(tags)
        else:
            where.append(
                f"""m.id IN (
                    SELECT mt.model_id FROM model_tags mt
                    JOIN tags t ON t.id = mt.tag_id
                    WHERE t.name IN ({placeholders})
                    GROUP BY mt.model_id
                    HAVING COUNT(DISTINCT t.name) = ?
                )"""
            )
            params.extend(tags)
            params.append(len(tags))

    cat = category_clause(category_ids, categories)
    if cat:
        where.append(cat[0])
        params.extend(cat[1])

    if library_id is not None:
        where.append("m.library_id = ?")
        params.append(int(library_id))

    if favorites_only:
        where.append("m.id IN (SELECT f.model_id FROM favorites f)")

    if duplicates_only:
        where.append(
            """m.file_hash IS NOT NULL AND m.file_hash != ''
            AND m.file_hash IN (
                SELECT file_hash FROM models
                WHERE file_hash IS NOT NULL AND file_hash != ''
                  AND status = 'active'
                GROUP BY file_hash
                HAVING COUNT(*) > 1
            )"""
        )

    if size_min:
        where.append("m.file_size >= ?")
        params.append(int(size_min))

    if size_max:
        where.append("m.file_size <= ?")
        params.append(int(size_max))

    days = _DATE_RANGE_DAYS.get(date_range or "")
    if days:
        where.append(f"m.created_at >= datetime('now', '-{days} days')")

    return where, params


def smart_rule_clauses(rules: dict) -> tuple[list[str], list]:
    """WHERE clauses for a smart collection's stored rules."""
    cat_ids = [
        int(i) for i in (rules.get("category_ids") or [])
        if str(i).lstrip("-").isdigit()
    ]
    return model_filter_clauses(
        format=rules.get("format") or None,
        tags=rules.get("tags") or None,
        tag_match=rules.get("tagMatch", "and"),
        category_ids=cat_ids,
        categories=rules.get("categories") or None,
        library_id=rules.get("library_id") or None,
        favorites_only=bool(rules.get("favoritesOnly")),
        duplicates_only=bool(rules.get("duplicatesOnly")),
        size_min=rules.get("sizeMin") or None,
        size_max=rules.get("sizeMax") or None,
        date_range=rules.get("dateRange") or None,
    )


async def collection_clauses(db, collection_id: int) -> tuple[list[str], list]:
    """WHERE clauses selecting a collection's models.

    A smart collection is evaluated from its rules on the server; any other
    collection by membership. An unknown id matches nothing via membership.
    """
    import json

    cursor = await db.execute(
        "SELECT is_smart, rules FROM collections WHERE id = ?", (collection_id,)
    )
    row = await cursor.fetchone()
    if row is not None:
        is_smart, raw = row[0], row[1]
        try:
            rules = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            rules = {}
        if is_smart and isinstance(rules, dict) and rules:
            return smart_rule_clauses(rules)
    return (
        ["m.id IN (SELECT cm.model_id FROM collection_models cm WHERE cm.collection_id = ?)"],
        [collection_id],
    )

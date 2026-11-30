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

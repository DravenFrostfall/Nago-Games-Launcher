"""Library view and drag-order decisions on game rows, independent of Qt and SQLite."""


def category_order(games, positions):
    """None means the full grid. An empty mapping means an empty category."""
    if positions is None:
        return games
    return sorted((g for g in games if g["id"] in positions),
                  key=lambda g: (positions[g["id"]], g["name"].lower()))


def filter_games(games, text, *, hidden, positions=None):
    """Return matching rows and the view count before the search is applied."""
    query = text.lower()
    matches = []
    total = 0
    for game in games:
        if positions is not None and game["id"] not in positions:
            continue
        if bool(game.get("hidden")) != hidden:
            continue
        total += 1
        if not query or query in game["name"].lower():
            matches.append(game)
    return category_order(matches, positions), total


def move_before(ids, source, target):
    """Return a changed order, or None for a stale or ineffective drag."""
    if source == target or source not in ids or (target != -1 and target not in ids):
        return None
    moved = list(ids)
    moved.remove(source)
    moved.insert(len(moved) if target == -1 else moved.index(target), source)
    return moved if moved != ids else None


def replace_visible_slots(scope, moved):
    """Leave hidden and unmatched cards in place. Reject changed membership."""
    visible = set(moved)
    if len(visible) != len(moved) or not visible.issubset(g["id"] for g in scope):
        return None
    replacements = iter(moved)
    return [next(replacements) if g["id"] in visible else g["id"] for g in scope]

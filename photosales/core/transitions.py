"""状態の移し方。表にない移り方はエラーにする（docs/state-transitions.md）。"""


class InvalidTransition(Exception):
    pass


def move(obj, field, new, table):
    old = getattr(obj, field)
    if old == new:
        return False
    if new not in table.get(old, ()):
        raise InvalidTransition(f"{type(obj).__name__}.{field}: {old} → {new}")
    setattr(obj, field, new)
    return True

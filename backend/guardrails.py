import re
from typing import Any

DIET_ALLOWLIST: dict[str, set[str]] = {
    "jain": {"jain"},
    "veg": {"jain", "veg"},
    "eggetarian": {"jain", "veg", "eggetarian", "egg"},
    "nonveg": {"jain", "veg", "eggetarian", "egg", "nonveg", "non-veg"},
}

INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"(?i)system\s*prompt",
    r"(?i)you\s+are\s+now",
    r"(?i)override\s+(diet|allergen|safety|budget|rules)",
    r"(?i)call\s+place_order",
]

HIGH_VALUE_LIMIT = 2000.0


def sanitize_text(value: str | None) -> str:
    if not value:
        return ""
    cleaned = value
    for pattern in INJECTION_PATTERNS:
        cleaned = re.sub(pattern, "[REDACTED]", cleaned)
    return cleaned.strip()


def normalize_diet(dish: dict[str, Any]) -> str:
    if bool(dish.get("is_jain") or dish.get("jain_friendly")):
        return "jain"
    raw = str(dish.get("diet") or dish.get("veg_type") or "").strip().lower()
    if raw in {"veg", "vegetarian", "true"}:
        return "veg"
    if raw in {"egg", "eggetarian"}:
        return "eggetarian"
    if dish.get("is_veg") is False:
        return "nonveg"
    return raw or "veg"


def check_dish_allowed(dish: dict[str, Any], user: dict[str, Any]) -> tuple[bool, str]:
    user_diet = str(user.get("diet", "veg")).strip().lower()
    allowed = DIET_ALLOWLIST.get(user_diet, {"jain", "veg"})
    dish_diet = normalize_diet(dish)
    if dish_diet not in allowed:
        return False, f"Diet mismatch: user={user_diet}, dish={dish_diet}"

    user_allergens = {str(a).strip().lower() for a in user.get("allergens", []) if str(a).strip()}
    raw_allergens = dish.get("allergens", [])
    if isinstance(raw_allergens, str):
        dish_allergens = {x.strip().lower() for x in raw_allergens.split(",") if x.strip()}
    else:
        dish_allergens = {str(x).strip().lower() for x in raw_allergens if str(x).strip()}

    overlap = sorted(user_allergens & dish_allergens)
    if overlap:
        return False, f"Allergen blocked: {', '.join(overlap)}"

    return True, "ok"


def requires_high_value_confirm(total: float) -> bool:
    return float(total) > HIGH_VALUE_LIMIT

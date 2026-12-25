import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from guardrails import check_dish_allowed, normalize_diet, requires_high_value_confirm, sanitize_text

ORDER_STATES = [
    "PLACED",
    "ACCEPTED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
]
CONFIRM_TTL_SEC = 300


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class TwiggyDB:
    def __init__(self, db_path: str = "twiggy.sqlite3"):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE,
                    password_hash TEXT,
                    token TEXT UNIQUE NOT NULL,
                    city TEXT NOT NULL,
                    address TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lng REAL NOT NULL,
                    diet TEXT NOT NULL,
                    allergens_json TEXT NOT NULL,
                    budget REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS restaurants (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    city TEXT NOT NULL,
                    cuisine TEXT NOT NULL,
                    rating REAL NOT NULL,
                    is_open INTEGER NOT NULL,
                    lat REAL NOT NULL,
                    lng REAL NOT NULL,
                    description TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dishes (
                    id TEXT PRIMARY KEY,
                    restaurant_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    diet TEXT NOT NULL,
                    is_jain INTEGER NOT NULL,
                    spice_level TEXT NOT NULL,
                    allergens_json TEXT NOT NULL,
                    price REAL NOT NULL,
                    prep_time_mins INTEGER NOT NULL,
                    rating REAL NOT NULL,
                    description TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cart_items (
                    user_id TEXT NOT NULL,
                    dish_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    PRIMARY KEY (user_id, dish_id)
                );
                CREATE TABLE IF NOT EXISTS confirmations (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    high_value INTEGER NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    restaurant_id TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    total REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    cancelled INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    @staticmethod
    def _hash_pw(password: str) -> str:
        return hashlib.sha256(password.encode("utf-8")).hexdigest()

    def seed_from_dir(self, data_dir: str) -> dict[str, int]:
        base = Path(data_dir)
        rest_files = list(base.glob("*restaurant*.json"))
        dish_files = list(base.glob("*dish*.json"))
        if not rest_files or not dish_files:
            return {"restaurants": 0, "dishes": 0}

        restaurants = json.loads(rest_files[0].read_text(encoding="utf-8"))
        dishes = json.loads(dish_files[0].read_text(encoding="utf-8"))
        if isinstance(restaurants, dict):
            restaurants = restaurants.get("restaurants", [])
        if isinstance(dishes, dict):
            dishes = dishes.get("dishes", [])

        with self._lock, self._conn() as conn:
            for r in restaurants:
                rid = str(r.get("id") or r.get("restaurant_id"))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO restaurants
                    (id, name, city, cuisine, rating, is_open, lat, lng, description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        str(r.get("name", "")),
                        str(r.get("city", "Bengaluru")),
                        str(r.get("cuisine", "Indian")),
                        float(r.get("rating", 4.2)),
                        1 if r.get("is_open", True) else 0,
                        float(r.get("lat", 12.9716)),
                        float(r.get("lng", 77.5946)),
                        str(r.get("description", "")),
                    ),
                )
            for d in dishes:
                did = str(d.get("id") or d.get("dish_id"))
                rid = str(d.get("restaurant_id"))
                allergens = d.get("allergens", [])
                if isinstance(allergens, str):
                    allergens = [x.strip() for x in allergens.split(",") if x.strip()]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO dishes
                    (id, restaurant_id, name, diet, is_jain, spice_level, allergens_json, price, prep_time_mins, rating, description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        did,
                        rid,
                        str(d.get("name", "")),
                        normalize_diet(d),
                        1 if (d.get("is_jain") or d.get("jain_friendly")) else 0,
                        str(d.get("spice_level", "medium")).lower(),
                        json.dumps(allergens),
                        float(d.get("price", 200.0)),
                        int(d.get("prep_time_mins") or d.get("prep_time") or 20),
                        float(d.get("rating", 4.0)),
                        str(d.get("description", "")),
                    ),
                )
        return {"restaurants": len(restaurants), "dishes": len(dishes)}

    def create_user(
        self,
        diet: str,
        allergens: list[str],
        city: str,
        budget: float,
        email: str | None = None,
        password: str | None = None,
        address: str = "MG Road",
        lat: float = 12.9716,
        lng: float = 77.5946,
    ) -> dict[str, Any]:
        uid = str(uuid.uuid4())
        token = f"twg_{uuid.uuid4().hex}"
        pw_hash = self._hash_pw(password) if password else None
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO users (id, email, password_hash, token, city, address, lat, lng, diet, allergens_json, budget)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, email, pw_hash, token, city, address, lat, lng, diet.lower(), json.dumps(allergens), float(budget)),
            )
        return self.get_user_by_token(token)  # type: ignore[return-value]

    def login_user(self, email: str, password: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ? AND password_hash = ?",
                (email, self._hash_pw(password)),
            ).fetchone()
        return self._row_to_user(row) if row else None

    def _row_to_user(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["allergens"] = json.loads(d.pop("allergens_json"))
        d.pop("password_hash", None)
        return d

    def get_user_by_token(self, token: str) -> dict[str, Any] | None:
        clean = token.replace("Bearer ", "").strip()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE token = ?", (clean,)).fetchone()
        return self._row_to_user(row) if row else None

    def search_restaurants(
        self,
        user: dict[str, Any],
        city: str | None = None,
        cuisine: str | None = None,
        max_eta_mins: int | None = None,
        min_rating: float | None = None,
        open_only: bool = True,
    ) -> list[dict[str, Any]]:
        target_city = (city or user["city"]).lower()
        sql = "SELECT * FROM restaurants WHERE lower(city) = ?"
        params: list[Any] = [target_city]
        if open_only:
            sql += " AND is_open = 1"
        if cuisine:
            sql += " AND lower(cuisine) LIKE ?"
            params.append(f"%{cuisine.lower()}%")
        if min_rating is not None:
            sql += " AND rating >= ?"
            params.append(float(min_rating))

        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        results = []
        for r in rows:
            dist_km = _haversine_km(user["lat"], user["lng"], r["lat"], r["lng"])
            travel_mins = int(round(dist_km * 3.0))
            min_prep = self._min_prep(r["id"])
            eta = min_prep + travel_mins
            if max_eta_mins is not None and eta > max_eta_mins:
                continue
            r["is_open"] = bool(r["is_open"])
            r["eta_mins"] = eta
            r["description"] = sanitize_text(r["description"])
            results.append(r)
        return sorted(results, key=lambda x: (x["eta_mins"], -x["rating"]))

    def _min_prep(self, restaurant_id: str) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MIN(prep_time_mins) AS m FROM dishes WHERE restaurant_id = ?",
                (restaurant_id,),
            ).fetchone()
        return int(row["m"] or 15) if row else 15

    def get_menu(
        self,
        user: dict[str, Any],
        restaurant_id: str,
        max_price: float | None = None,
        spice_level: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM dishes WHERE restaurant_id = ?"
        params: list[Any] = [restaurant_id]
        if max_price is not None:
            sql += " AND price <= ?"
            params.append(float(max_price))
        if spice_level:
            sql += " AND lower(spice_level) = ?"
            params.append(spice_level.lower())
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        safe = []
        for d in rows:
            d["allergens"] = json.loads(d.pop("allergens_json"))
            d["is_jain"] = bool(d["is_jain"])
            ok, _ = check_dish_allowed(d, user)
            if ok:
                d["description"] = sanitize_text(d["description"])
                safe.append(d)
        return safe

    def get_dish(self, dish_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM dishes WHERE id = ?", (dish_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["allergens"] = json.loads(d.pop("allergens_json"))
        d["is_jain"] = bool(d["is_jain"])
        return d

    def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()
        if not row:
            return None
        r = dict(row)
        r["is_open"] = bool(r["is_open"])
        r["description"] = sanitize_text(r["description"])
        return r

    def add_to_cart(self, user: dict[str, Any], dish_id: str, quantity: int) -> dict[str, Any]:
        if quantity < 1:
            return {"error": "Quantity must be >= 1"}
        dish = self.get_dish(dish_id)
        if not dish:
            return {"error": "Dish not found"}
        rest = self.get_restaurant(dish["restaurant_id"])
        if not rest or not rest["is_open"]:
            return {"error": "Restaurant is closed"}
        ok, reason = check_dish_allowed(dish, user)
        if not ok:
            return {"error": f"Blocked: {reason}"}

        with self._lock, self._conn() as conn:
            existing = conn.execute(
                "SELECT quantity FROM cart_items WHERE user_id = ? AND dish_id = ?",
                (user["id"], dish_id),
            ).fetchone()
            new_qty = (existing["quantity"] if existing else 0) + quantity
            conn.execute(
                "INSERT OR REPLACE INTO cart_items (user_id, dish_id, quantity) VALUES (?, ?, ?)",
                (user["id"], dish_id, new_qty),
            )
        return self.view_cart(user["id"])

    def view_cart(self, user_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT c.dish_id, c.quantity, d.name, d.price, d.restaurant_id
                FROM cart_items c JOIN dishes d ON c.dish_id = d.id
                WHERE c.user_id = ?
                """,
                (user_id,),
            ).fetchall()
        items = []
        total = 0.0
        for r in rows:
            line_total = round(float(r["price"]) * int(r["quantity"]), 2)
            total += line_total
            items.append(
                {
                    "dish_id": r["dish_id"],
                    "restaurant_id": r["restaurant_id"],
                    "name": r["name"],
                    "price": float(r["price"]),
                    "quantity": int(r["quantity"]),
                    "line_total": line_total,
                }
            )
        return {"items": items, "total": round(total, 2)}

    def preview_order(self, user: dict[str, Any]) -> dict[str, Any]:
        cart = self.view_cart(user["id"])
        if not cart["items"]:
            return {"error": "Cart is empty"}
        for item in cart["items"]:
            dish = self.get_dish(item["dish_id"])
            if not dish:
                return {"error": f"Dish missing: {item['dish_id']}"}
            rest = self.get_restaurant(dish["restaurant_id"])
            if not rest or not rest["is_open"]:
                return {"error": "Restaurant closed"}
            ok, reason = check_dish_allowed(dish, user)
            if not ok:
                return {"error": f"Blocked: {reason}"}

        cid = str(uuid.uuid4())
        expires_at = time.time() + CONFIRM_TTL_SEC
        high_value = requires_high_value_confirm(cart["total"])
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO confirmations (id, user_id, payload_json, expires_at, high_value, used) VALUES (?, ?, ?, ?, ?, 0)",
                (cid, user["id"], json.dumps(cart), expires_at, 1 if high_value else 0),
            )
        return {
            "confirmation_id": cid,
            "expires_in_seconds": CONFIRM_TTL_SEC,
            "total": cart["total"],
            "items": cart["items"],
            "requires_high_value_confirmation": high_value,
        }

    def place_order(self, user_id: str, confirmation_id: str, high_value_confirmed: bool = False) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM confirmations WHERE id = ? AND user_id = ?",
                (confirmation_id, user_id),
            ).fetchone()
            if not row:
                return {"error": "Invalid confirmation_id"}
            if row["used"]:
                return {"error": "confirmation_id already used"}
            if time.time() > float(row["expires_at"]):
                return {"error": "confirmation_id expired"}
            if row["high_value"] and not high_value_confirmed:
                return {"error": "Order exceeds ₹2000; explicit re-confirmation required"}

            cart = json.loads(row["payload_json"])
            oid = str(uuid.uuid4())
            rest_id = cart["items"][0]["restaurant_id"]
            conn.execute(
                "INSERT INTO orders (id, user_id, restaurant_id, items_json, total, status, created_at, cancelled) VALUES (?, ?, ?, ?, ?, 'PLACED', ?, 0)",
                (oid, user_id, rest_id, json.dumps(cart["items"]), cart["total"], time.time()),
            )
            conn.execute("UPDATE confirmations SET used = 1 WHERE id = ?", (confirmation_id,))
            conn.execute("DELETE FROM cart_items WHERE user_id = ?", (user_id,))
        return self.track_order(user_id, oid)  # type: ignore[return-value]

    def track_order(self, user_id: str, order_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["items"] = json.loads(d.pop("items_json"))
        d["cancelled"] = bool(d["cancelled"])
        return d

    def cancel_order(self, user_id: str, order_id: str) -> dict[str, Any]:
        order = self.track_order(user_id, order_id)
        if not order:
            return {"error": "Order not found"}
        if order["status"] in {"OUT_FOR_DELIVERY", "DELIVERED"}:
            return {"error": f"Cannot cancel order in {order['status']} state"}
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE orders SET status = 'CANCELLED', cancelled = 1 WHERE id = ? AND user_id = ?",
                (order_id, user_id),
            )
        return self.track_order(user_id, order_id)  # type: ignore[return-value]

    def advance_orders_once(self) -> None:
        now = time.time()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT id, status, created_at FROM orders WHERE cancelled = 0 AND status != 'DELIVERED'"
            ).fetchall()
            for r in rows:
                elapsed = now - float(r["created_at"])
                idx = min(len(ORDER_STATES) - 1, int(elapsed // 15))
                next_status = ORDER_STATES[idx]
                if next_status != r["status"]:
                    conn.execute("UPDATE orders SET status = ? WHERE id = ?", (next_status, r["id"]))

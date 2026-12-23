"""Простая админка каталога внутри личного чата с ботом."""

import html
import re
import secrets
from dataclasses import dataclass, field, replace

from models import Property
from pricing import monthly_price, price, validate_price_text
from catalog_labels import BUTTON_TEXT_HINT, validate_button_text
from field_input import OPTIONAL_TEXT_FIELDS, is_skip_command
from card_header import CardHeader, HEADER_MAX_LENGTH, call_with_emoji_fallback


ADDRESS_HINT = "Полный адрес будет в карточке отдельной строкой с 📍. Текст кнопок задаётся отдельно."
PRICE_INPUT_HINT = "Введите цену текстом до 50 символов, например «71 тыс.», «10,1 млн.» или «по запросу»."

STEPS = (
    ("title", "Заголовок карточки (короткое название без адреса, до 80 символов). Если не нужен — /skip:"),
    ("price", "Аренда в месяц с НДС (текст до 50 символов, например «71 тыс.»):"),
    ("sale_price", "Цена продажи (текст до 50 символов, например «10,1 млн.»):"),
    ("area", "Площадь в м² (например, 82 или 82,5):"),
    ("location", f"Адрес объекта (до 100 символов):\n{ADDRESS_HINT}"),
    ("rent_button_text", f"Текст кнопки в списке «Аренда»:\n{BUTTON_TEXT_HINT}"),
    ("sale_button_text", f"Текст кнопки в списке «Продажа»:\n{BUTTON_TEXT_HINT}"),
    ("rooms", "Тип помещения (например, «офис»):"),
    ("teaser", "Краткое описание (до 200 символов). Если не нужно — /skip:"),
    ("description", "Полное описание для карточки (до 800 символов):"),
    ("features", "Особенности через запятую (до 5 пунктов). Если не нужны — /skip:"),
)
FIELD_LABELS = {
    "title": "Заголовок", "price": "Аренда в месяц", "sale_price": "Цена продажи", "area": "Площадь", "location": "Адрес",
    "rent_button_text": "Текст кнопки — аренда", "sale_button_text": "Текст кнопки — продажа",
    "rooms": "Тип помещения", "teaser": "Краткое описание", "description": "Описание",
    "features": "Особенности",
}
MAX_LENGTHS = {"title": 80, "location": 100, "rooms": 50, "teaser": 200, "description": 800}


@dataclass
class AdminState:
    mode: str
    step: int = 0
    values: dict = field(default_factory=dict)
    photos: list = field(default_factory=list)
    item_id: int = 0
    field_name: str = ""
    token: str = ""


def button(label, data):
    return {"text": label, "callback_data": data}


def parse_value(name, raw):
    value = raw.strip()
    if is_skip_command(value):
        if name in OPTIONAL_TEXT_FIELDS:
            return ""
        if name == "features":
            return ()
        raise ValueError("Это поле обязательно. Введите значение или отправьте /cancel для отмены.")
    if name in ("price", "sale_price"):
        return validate_price_text(value)
    if name in ("rent_button_text", "sale_button_text"):
        return validate_button_text(value)
    if name == "area":
        normalized = re.sub(r"[\s\u00a0]", "", value).replace(",", ".")
        if len(normalized) > 10 or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", normalized) or not 0 < float(normalized) < 10**6:
            raise ValueError("Введите площадь числом, например 82 или 82,5.")
        return float(normalized)
    if name == "features":
        features = tuple(part.strip() for part in re.split(r"[,\n]", value) if part.strip())
        if len(features) > 5 or any(len(part) > 40 for part in features):
            raise ValueError("Можно указать до 5 особенностей, каждая — до 40 символов.")
        return features
    if not value:
        raise ValueError("Поле не может быть пустым.")
    if len(value) > MAX_LENGTHS[name]:
        raise ValueError(f"Слишком длинный текст. Максимум {MAX_LENGTHS[name]} символов.")
    return value


class AdminPanel:
    def __init__(self, api, db, admin_ids, preview_sender):
        self.api = api
        self.db = db
        self.admin_ids = set(admin_ids)
        self.preview_sender = preview_sender
        self.states = {}

    def is_admin(self, user_id):
        return user_id in self.admin_ids

    def _send(self, chat_id, text, rows=None):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if rows:
            params["reply_markup"] = {"inline_keyboard": rows}
        return call_with_emoji_fallback(self.api, "sendMessage", **params)

    def menu(self, chat_id):
        self._send(chat_id, "⚙️ Управление объектами", [
            [button("🏠 Список объектов", "adm:list")],
            [button("➕ Добавить объект", "adm:add")],
            [button("Шапка всех карточек", "adm:header")],
        ])

    def header_menu(self, chat_id):
        header = self.db.get_card_header()
        self._send(chat_id, "<b>Шапка всех карточек</b>\n\n"
                   + (header.as_html() or "<i>Шапка отключена.</i>")
                   + "\n\nЭтот текст показан в конце каждого объекта в аренде и продаже. "
                   "Изменение действует для всех объектов при следующем открытии.", [
            [button("✏️ Изменить шапку", "adm:editheader")],
            [button("← Меню", "adm:menu")],
        ])

    def preview_item(self, chat_id, item, *, draft=False, mode="rent"):
        label = "Черновик — ещё не виден посетителям." if draft else "Предпросмотр карточки."
        self._send(chat_id, f"👁 {label}")
        self.preview_sender(self.api, chat_id, item, mode=mode, header=self.db.get_card_header())
        label_text = item.sale_button_text if mode == "sale" else item.rent_button_text
        self._send(chat_id, f"Текст кнопки в списке {'продажи' if mode == 'sale' else 'аренды'}:\n{html.escape(label_text)}")
        state = self.states.get(chat_id) if draft else None
        prefix = f"adm:previewdraft:{state.token}" if state else f"adm:preview:{item.id}"
        self._send(chat_id, "Предпросмотр цены:", [
            [button("Аренда", f"{prefix}:rent"), button("Продажа", f"{prefix}:sale")]
        ])
        if draft:
            state = self.states.get(chat_id)
            if state and state.mode == "confirm_create":
                self._confirm_create(chat_id, state)
            elif state and state.mode == "choose_visibility":
                self._choose_visibility(chat_id, state)
            else:
                self._next_create_prompt(chat_id, state)
        else:
            self._send(chat_id, "Вернуться к управлению объектом:", [
                [button("🖼 Фото", f"adm:photos:{item.id}"), button("← К объекту", f"adm:edit:{item.id}")]
            ])

    @staticmethod
    def draft_property(state):
        values = state.values
        return Property(
            0, values["title"], values["price"], values["area"], values["location"],
            values["rooms"], values["teaser"], values["description"],
            tuple(values["features"]), tuple(state.photos),
            sale_price=values["sale_price"],
            rent_button_text=values["rent_button_text"], sale_button_text=values["sale_button_text"],
            rent_enabled=values.get("rent_enabled", True), sale_enabled=values.get("sale_enabled", True),
        )

    def list_menu(self, chat_id):
        rows = []
        for item in self.db.list_properties(active_only=False):
            icon = "✅" if self.db.is_active(item.id) else "🙈"
            rows.append([button(f"{icon} #{item.id} {item.location}", f"adm:edit:{item.id}")])
        rows.append([button("➕ Добавить", "adm:add"), button("← Меню", "adm:menu")])
        self._send(chat_id, "Объекты (🙈 — скрыт):", rows)

    def edit_menu(self, chat_id, item_id):
        item = self.db.get_property(item_id, active_only=False)
        if item is None:
            self._send(chat_id, "Объект уже удалён.")
            self.list_menu(chat_id)
            return
        rows = [
            [button("Заголовок", f"adm:field:{item_id}:title"), button("Адрес", f"adm:field:{item_id}:location")],
            [button("Текст кнопки в каталоге", f"adm:buttontexts:{item_id}")],
            [button("Аренда в месяц", f"adm:field:{item_id}:price"), button("Цена продажи", f"adm:field:{item_id}:sale_price")],
            [button("Площадь", f"adm:field:{item_id}:area")],
            [button("Тип помещения", f"adm:field:{item_id}:rooms"), button("Краткое описание", f"adm:field:{item_id}:teaser")],
            [button("Описание", f"adm:field:{item_id}:description"), button("Особенности", f"adm:field:{item_id}:features")],
            [button("👁 Предпросмотр", f"adm:preview:{item_id}")],
            [button(f"🖼 Фото ({len(item.photos)})", f"adm:photos:{item_id}")],
            [button("Скрыть из аренды" if item.rent_enabled else "Показать в аренде",
                    f"adm:visibility:{item_id}:rent:{int(not item.rent_enabled)}")],
            [button("Скрыть из продажи" if item.sale_enabled else "Показать в продаже",
                    f"adm:visibility:{item_id}:sale:{int(not item.sale_enabled)}")],
            [button("↑ Выше", f"adm:up:{item_id}"), button("↓ Ниже", f"adm:down:{item_id}")],
            [button("🗑 Удалить объект", f"adm:delete:{item_id}")],
            [button("← Список", "adm:list")],
        ]
        description = html.escape(item.description)
        amount = html.escape(f"Аренда: {monthly_price(item.price, with_vat=True)}")
        sale = html.escape(f"Продажа: {price(item.sale_price)}") if item.sale_price else "Продажа: цена по запросу"
        self._send(
            chat_id,
            f"<b>#{item.id} {html.escape(item.display_name)}</b>\n"
            f"Заголовок: {html.escape(item.title or '—')}\n"
            f"{amount} · {format(item.area, 'g').replace('.', ',')} м²\n"
            f"{sale}\n"
            f"📍 {html.escape(item.location)} · {html.escape(item.rooms)}\n"
            f"Аренда: {'показывается' if item.rent_enabled else 'скрыта'}\n"
            f"Продажа: {'показывается' if item.sale_enabled else 'скрыта'}\n\n"
            f"Кнопка аренды: {html.escape(item.rent_button_text)}\n"
            f"Кнопка продажи: {html.escape(item.sale_button_text)}\n\n"
            f"Кратко: {html.escape(item.teaser or '—')}\n"
            f"Описание: {description}\n"
            f"Особенности: {html.escape(', '.join(item.features) or '—')}",
            rows,
        )

    def button_text_menu(self, chat_id, item_id):
        item = self.db.get_property(item_id, active_only=False)
        if item is None:
            self.list_menu(chat_id)
            return
        self._send(chat_id,
            f"<b>Текст кнопок каталога</b>\n\n"
            f"Аренда: {html.escape(item.rent_button_text)}\n"
            f"Продажа: {html.escape(item.sale_button_text)}\n\n"
            "Выберите раздел, затем отправьте весь новый текст кнопки одним сообщением. "
            "Это отдельное поле: заголовок, адрес и цены карточки не меняются.", [
                [button("Аренда", f"adm:field:{item_id}:rent_button_text"),
                 button("Продажа", f"adm:field:{item_id}:sale_button_text")],
                [button("← К объекту", f"adm:edit:{item_id}")],
            ])

    def photo_menu(self, chat_id, item_id):
        item = self.db.get_property(item_id, active_only=False)
        if item is None:
            self.list_menu(chat_id)
            return
        rows = [[button("➕ Добавить фото", f"adm:addphoto:{item_id}")]]
        rows.append([button("👁 Вся карточка", f"adm:preview:{item_id}")])
        rows.extend(
            [button(f"Удалить фото {index}", f"adm:photodel:{item_id}:{photo['id']}")]
            for index, photo in enumerate(self.db.list_photos(item_id), start=1)
        )
        rows.append([button("← К объекту", f"adm:edit:{item_id}")])
        self._send(chat_id, f"🖼 Фото объекта #{item_id}: {len(item.photos)}/10\nПорядок — как при загрузке.", rows)

    def _next_create_prompt(self, chat_id, state):
        if state.step < len(STEPS):
            self._send(chat_id, f"Шаг {state.step + 1}/{len(STEPS)}. {STEPS[state.step][1]}\n/cancel — отмена")
        else:
            rows = [[button("👁 Предпросмотр", f"adm:previewdraft:{state.token}")]] if state.photos else None
            self._send(chat_id, "Пришлите от 1 до 10 фотографий сообщениями. После последней отправьте /done.\n/cancel — отмена", rows)

    def _choose_visibility(self, chat_id, state):
        self._send(chat_id, "Где показывать новый объект? Карточка ещё не сохранена.\n/cancel — отмена", [
            [button("Только аренда", f"adm:publish:{state.token}:rent")],
            [button("Только продажа", f"adm:publish:{state.token}:sale")],
            [button("Оба раздела", f"adm:publish:{state.token}:both")],
            [button("👁 Предпросмотр", f"adm:previewdraft:{state.token}")],
        ])

    def _confirm_create(self, chat_id, state):
        name = state.values["title"] or state.values["location"]
        sections = "аренда и продажа" if state.values["rent_enabled"] and state.values["sale_enabled"] else (
            "только аренда" if state.values["rent_enabled"] else "только продажа")
        self._send(chat_id, f"Создать «{html.escape(name)}» с {len(state.photos)} фото?\nПоказывать: {sections}.", [
            [button("👁 Предпросмотр", f"adm:previewdraft:{state.token}")],
            [button("Изменить разделы", f"adm:choosevisibility:{state.token}")],
            [button("✅ Сохранить", f"adm:save:{state.token}"), button("❌ Отмена", "adm:cancel")],
        ])

    def handle_message(self, message):
        chat_id = message["chat"]["id"]
        actor_id = (message.get("from") or {}).get("id")
        raw = (message.get("text") or "").strip()
        command = raw.split(maxsplit=1)[0].split("@", 1)[0] if raw else ""
        if command == "/admin":
            if not self.is_admin(actor_id):
                self._send(chat_id, "Нет доступа к админке.")
                return True
            self.states.pop(chat_id, None)
            self.menu(chat_id)
            return True
        if not self.is_admin(actor_id):
            return False
        if command in ("/start", "/catalog", "/help"):
            self.states.pop(chat_id, None)
            return False
        state = self.states.get(chat_id)
        if state is None:
            return False
        if command == "/cancel":
            self.states.pop(chat_id, None)
            self.menu(chat_id)
            return True
        if state.mode == "edit_header":
            try:
                header = CardHeader.from_message(message)
            except ValueError as exc:
                self._send(chat_id, html.escape(str(exc)))
                return True
            self.db.set_card_header(header)
            self.states.pop(chat_id, None)
            self._send(chat_id, "Шапка сохранена для всех карточек.")
            self.header_menu(chat_id)
            return True
        if state.mode == "create":
            if state.step < len(STEPS):
                name = STEPS[state.step][0]
                try:
                    state.values[name] = parse_value(name, raw)
                except ValueError as exc:
                    self._send(chat_id, html.escape(str(exc)))
                    self._next_create_prompt(chat_id, state)
                    return True
                state.step += 1
                self._next_create_prompt(chat_id, state)
                return True
            if message.get("photo"):
                if len(state.photos) >= 10:
                    self._send(chat_id, "Максимум 10 фотографий. Отправьте /done.")
                else:
                    state.photos.append(message["photo"][-1]["file_id"])
                    self._send(chat_id, f"Фото добавлено: {len(state.photos)}/10. Пришлите следующее или /done.", [
                        [button("👁 Предпросмотр", f"adm:previewdraft:{state.token}")]
                    ])
                return True
            if command == "/done":
                if not state.photos:
                    self._send(chat_id, "Нужна хотя бы одна фотография.")
                    return True
                state.mode = "choose_visibility"
                self._choose_visibility(chat_id, state)
                return True
            self._next_create_prompt(chat_id, state)
            return True
        if state.mode == "edit_field":
            try:
                value = parse_value(state.field_name, raw)
            except ValueError as exc:
                self._send(chat_id, html.escape(str(exc)))
                return True
            updated = self.db.update_property(state.item_id, state.field_name, value)
            self.states.pop(chat_id, None)
            if updated:
                self._send(chat_id, "Сохранено.")
                self.edit_menu(chat_id, state.item_id)
            else:
                self._send(chat_id, "Объект уже удалён.")
            return True
        if state.mode == "add_photo":
            if message.get("photo"):
                if not self.db.get_property(state.item_id, active_only=False):
                    self.states.pop(chat_id, None)
                    self._send(chat_id, "Объект уже удалён.")
                    return True
                if self.db.add_photo(state.item_id, message["photo"][-1]["file_id"]):
                    self._send(chat_id, "Фото добавлено. Пришлите ещё или /done.")
                else:
                    self._send(chat_id, "Достигнут лимит 10 фото. Отправьте /done.")
                return True
            if command == "/done":
                self.states.pop(chat_id, None)
                self.photo_menu(chat_id, state.item_id)
                return True
            self._send(chat_id, "Пришлите фотографию или /done для завершения.")
            return True
        if state.mode == "choose_visibility":
            self._choose_visibility(chat_id, state)
        else:
            self._send(chat_id, "Нажмите «Сохранить» или «Отмена» под предыдущим сообщением.")
        return True

    def handle_callback(self, query):
        data = query.get("data", "")
        if not data.startswith("adm:"):
            return False
        chat_id = query["message"]["chat"]["id"]
        actor_id = (query.get("from") or {}).get("id")
        if not self.is_admin(actor_id):
            self.api.call("answerCallbackQuery", callback_query_id=query["id"], text="Нет доступа.", show_alert=True)
            return True
        self.api.call("answerCallbackQuery", callback_query_id=query["id"])
        parts = data.split(":")
        action = parts[1] if len(parts) >= 2 else ""
        item_id = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
        if action == "menu":
            self.states.pop(chat_id, None)
            self.menu(chat_id)
        elif action == "list":
            self.list_menu(chat_id)
        elif action == "add":
            state = AdminState("create", token=secrets.token_hex(4))
            self.states[chat_id] = state
            self._next_create_prompt(chat_id, state)
        elif action == "header":
            self.states.pop(chat_id, None)
            self.header_menu(chat_id)
        elif action == "editheader":
            self.states[chat_id] = AdminState("edit_header")
            self._send(chat_id, f"Пришлите новую шапку целиком одним текстовым сообщением (до {HEADER_MAX_LENGTH} символов). "
                       "Можно скопировать текущий текст и изменить телефон. Логотип вставьте прямо в сообщение из набора эмодзи. "
                       "Шапка изменится сразу у всех объектов.\n/skip — убрать шапку\n/cancel — отмена")
        elif action == "cancel":
            self.states.pop(chat_id, None)
            self.menu(chat_id)
        elif action == "previewdraft":
            state = self.states.get(chat_id)
            if (state and state.mode in ("create", "choose_visibility", "confirm_create")
                    and state.step == len(STEPS) and state.photos
                    and len(parts) in (3, 4) and parts[2] == state.token
                    and (len(parts) == 3 or parts[3] in ("rent", "sale"))):
                self.preview_item(chat_id, self.draft_property(state), draft=True, mode=parts[3] if len(parts) == 4 else "rent")
            else:
                self._send(chat_id, "Черновик уже недоступен.")
        elif action == "choosevisibility":
            state = self.states.get(chat_id)
            if state and state.mode == "confirm_create" and len(parts) == 3 and parts[2] == state.token:
                state.mode = "choose_visibility"
                self._choose_visibility(chat_id, state)
            else:
                self._send(chat_id, "Черновик уже недоступен.")
        elif action == "publish":
            state = self.states.get(chat_id)
            if (state and state.mode == "choose_visibility" and len(parts) == 4
                    and parts[2] == state.token and parts[3] in ("rent", "sale", "both")):
                state.values["rent_enabled"] = parts[3] in ("rent", "both")
                state.values["sale_enabled"] = parts[3] in ("sale", "both")
                state.mode = "confirm_create"
                self._confirm_create(chat_id, state)
            else:
                self._send(chat_id, "Черновик уже недоступен.")
        elif action == "save":
            state = self.states.get(chat_id)
            if state and state.mode == "confirm_create" and len(parts) == 3 and parts[2] == state.token:
                item_id = self.db.create_property(state.values, state.photos)
                self.states.pop(chat_id, None)
                self._send(chat_id, f"Объект #{item_id} создан.")
                self.edit_menu(chat_id, item_id)
            elif state and state.mode == "choose_visibility" and len(parts) == 3 and parts[2] == state.token:
                self._choose_visibility(chat_id, state)
            else:
                self._send(chat_id, "Эта операция уже завершена.")
        elif item_id is None:
            self._send(chat_id, "Не удалось определить объект.")
        elif action == "edit":
            self.edit_menu(chat_id, item_id)
        elif action == "buttontexts":
            self.button_text_menu(chat_id, item_id)
        elif action == "preview" and (len(parts) == 3 or (len(parts) == 4 and parts[3] in ("rent", "sale"))):
            item = self.db.get_property(item_id, active_only=False)
            if item:
                self.preview_item(chat_id, item, mode=parts[3] if len(parts) == 4 else "rent")
            else:
                self._send(chat_id, "Объект уже удалён.")
        elif action == "field" and len(parts) == 4 and parts[3] in FIELD_LABELS:
            if self.db.get_property(item_id, active_only=False):
                self.states[chat_id] = AdminState("edit_field", item_id=item_id, field_name=parts[3])
                hint = f"\n{ADDRESS_HINT}" if parts[3] == "location" else ""
                if parts[3] in ("price", "sale_price"):
                    hint = f"\n{PRICE_INPUT_HINT}"
                if parts[3] in ("rent_button_text", "sale_button_text"):
                    hint = f"\n{BUTTON_TEXT_HINT}"
                if parts[3] == "title":
                    hint = "\nЕсли заголовок не нужен, отправьте /skip — он будет убран из карточки."
                if parts[3] in ("teaser", "features"):
                    hint = "\nЧтобы очистить это поле, отправьте /skip."
                self._send(chat_id, f"Новое значение поля «{FIELD_LABELS[parts[3]]}»:{hint}\n/cancel — отмена")
        elif action == "photos":
            self.photo_menu(chat_id, item_id)
        elif action == "addphoto":
            if self.db.get_property(item_id, active_only=False):
                self.states[chat_id] = AdminState("add_photo", item_id=item_id)
                self._send(chat_id, "Пришлите новые фотографии (до 10 всего). После последней отправьте /done.\n/cancel — отмена")
        elif action == "photodel" and len(parts) == 4 and parts[3].isdigit():
            item = self.db.get_property(item_id, active_only=False)
            photos = self.db.list_photos(item_id) if item else []
            selected = next(((index, photo) for index, photo in enumerate(photos, 1)
                             if photo["id"] == int(parts[3])), None)
            if selected:
                index, photo = selected
                caption = f"Фото {index} из {len(photos)} · {html.escape(item.display_name)}"
                self.preview_sender(self.api, chat_id, replace(item, photos=(photo["media"],)), caption=caption)
                self._send(chat_id, f"Удалить фото {index}?", [
                    [button("Да, удалить", f"adm:confirmphotodel:{item_id}:{parts[3]}"),
                     button("Отмена", f"adm:photos:{item_id}")]
                ])
        elif action == "confirmphotodel" and len(parts) == 4 and parts[3].isdigit():
            self.db.remove_photo(item_id, int(parts[3]))
            self.photo_menu(chat_id, item_id)
        elif (action == "visibility" and len(parts) == 5
              and parts[3] in ("rent", "sale") and parts[4] in ("0", "1")):
            self.db.set_mode_active(item_id, parts[3], parts[4] == "1")
            self.edit_menu(chat_id, item_id)
        elif action == "toggle":
            self._send(chat_id, "Эта кнопка устарела. Теперь аренду и продажу можно скрывать отдельно:")
            self.edit_menu(chat_id, item_id)
        elif action in ("up", "down"):
            self.db.move_property(item_id, -1 if action == "up" else 1)
            self.edit_menu(chat_id, item_id)
        elif action == "delete":
            item = self.db.get_property(item_id, active_only=False)
            if item:
                self._send(chat_id, f"Удалить «{html.escape(item.display_name)}» без возможности отмены?", [
                    [button("Да, удалить", f"adm:confirmdelete:{item_id}"), button("Отмена", f"adm:edit:{item_id}")]
                ])
        elif action == "confirmdelete":
            self.db.delete_property(item_id)
            self._send(chat_id, f"Объект #{item_id} удалён.")
            self.list_menu(chat_id)
        return True

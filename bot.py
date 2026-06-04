import asyncio
import html
import json
import logging
import os
import random
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChatPermissions,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from dotenv import load_dotenv


MIN_PLAYERS = 4
DISCUSSION_SECONDS = 60
LOBBY_TIMEOUT_SECONDS = 5 * 60
WIN_REWARD = 100
SKIP_VOTE_ID = 0
ASSETS_DIR = Path(__file__).with_name("assets")
ACCOUNTS_PATH = Path(__file__).with_name("players.json")
DEFAULT_BOT_CHANNEL_URL = "https://t.me/your_channel"
PHASE_IMAGES = {
    "lobby": ASSETS_DIR / "phase-lobby.png",
    "night": ASSETS_DIR / "phase-night.png",
    "morning": ASSETS_DIR / "phase-morning.png",
    "discussion": ASSETS_DIR / "phase-discussion.png",
    "vote": ASSETS_DIR / "phase-vote.png",
}
MENU_IMAGES = {
    "main": ASSETS_DIR / "menu-main.png",
    "profile": ASSETS_DIR / "menu-profile.png",
    "shop": ASSETS_DIR / "menu-shop.png",
    "donate": ASSETS_DIR / "menu-donate.png",
    "channel": ASSETS_DIR / "menu-channel.png",
}
SHOP_ITEMS = {
    "black_card": {
        "title": "Черная карта",
        "price": 150,
        "description": "Коллекционный пропуск в закрытый клуб города.",
    },
    "night_badge": {
        "title": "Значок свидетеля",
        "price": 250,
        "description": "Тихий знак игрока, который видел слишком много.",
    },
    "city_mask": {
        "title": "Маска города",
        "price": 400,
        "description": "Косметический предмет для будущих игровых фишек.",
    },
}


class Role(str, Enum):
    MAFIA = "mafia"
    SHERIFF = "sheriff"
    DOCTOR = "doctor"
    MISTRESS = "mistress"
    CITIZEN = "citizen"

    @property
    def title(self) -> str:
        return {
            Role.MAFIA: "🕶️ Мафия",
            Role.SHERIFF: "🕵️ Шериф",
            Role.DOCTOR: "💊 Доктор",
            Role.MISTRESS: "💋 Любовница",
            Role.CITIZEN: "🏘️ Мирный житель",
        }[self]

    @property
    def private_description(self) -> str:
        return {
            Role.MAFIA: "Ночью выберите жертву. Ваша цель - убрать мирных и не выдать себя днем.",
            Role.SHERIFF: "Ночью выберите игрока для проверки. Бот скажет, мафия это или нет.",
            Role.DOCTOR: "Ночью выберите игрока, которого хотите спасти от убийства.",
            Role.MISTRESS: (
                "Вы играете на стороне мафии. Сначала участвуете в выборе жертвы, "
                "потом отдельно блокируете активную роль выбранного игрока."
            ),
            Role.CITIZEN: "У вас нет ночного действия. Днем ищите мафию и голосуйте.",
        }[self]


@dataclass
class Player:
    user_id: int
    full_name: str
    username: str | None = None
    role: Role | None = None
    is_alive: bool = True

    @property
    def mention(self) -> str:
        safe_name = html.escape(self.full_name)
        return f'<a href="tg://user?id={self.user_id}">{safe_name}</a>'

    @property
    def label(self) -> str:
        if self.username:
            return f"@{self.username}"
        return self.full_name

    @property
    def safe_label(self) -> str:
        return html.escape(self.label)


@dataclass
class Game:
    game_id: str
    chat_id: int
    creator_id: int
    status: str = "lobby"
    players: dict[int, Player] = field(default_factory=dict)
    round_no: int = 0
    lobby_message_id: int | None = None
    vote_message_id: int | None = None
    mafia_votes: dict[int, int | None] = field(default_factory=dict)
    sheriff_checks: dict[int, int] = field(default_factory=dict)
    doctor_saves: dict[int, int] = field(default_factory=dict)
    mistress_blocks: dict[int, int] = field(default_factory=dict)
    day_votes: dict[int, int] = field(default_factory=dict)
    original_chat_permissions: ChatPermissions | None = None
    two_player_day_after_skip: bool = False
    announced_done_roles: set[Role] = field(default_factory=set)
    night_role_message_ids: dict[Role, int] = field(default_factory=dict)
    current_night_role: Role | None = None
    lobby_cancel_task: asyncio.Task[None] | None = field(default=None, repr=False, compare=False)

    @property
    def alive_players(self) -> list[Player]:
        return [player for player in self.players.values() if player.is_alive]

    @property
    def alive_mafia(self) -> list[Player]:
        return [player for player in self.alive_players if player.role == Role.MAFIA]

    @property
    def alive_mafia_team(self) -> list[Player]:
        return [
            player
            for player in self.alive_players
            if player.role in {Role.MAFIA, Role.MISTRESS}
        ]

    @property
    def alive_town(self) -> list[Player]:
        return [
            player
            for player in self.alive_players
            if player.role not in {Role.MAFIA, Role.MISTRESS}
        ]


router = Router()
active_games_by_chat: dict[int, Game] = {}
games_by_id: dict[str, Game] = {}
player_accounts: dict[str, dict] = {}
accounts_lock = asyncio.Lock()


def bot_channel_url() -> str:
    return os.getenv("BOT_CHANNEL_URL", DEFAULT_BOT_CHANNEL_URL)


def empty_account(user_id: int, full_name: str, username: str | None = None) -> dict:
    return {
        "user_id": user_id,
        "full_name": full_name,
        "username": username,
        "money": 0,
        "games_played": 0,
        "wins": 0,
        "losses": 0,
        "inventory": [],
    }


def load_accounts() -> dict[str, dict]:
    if not ACCOUNTS_PATH.exists():
        return {}

    try:
        raw = json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        logging.warning("Could not load player accounts from %s: %s", ACCOUNTS_PATH, error)
        return {}

    if not isinstance(raw, dict):
        return {}
    return raw


def save_accounts() -> None:
    ACCOUNTS_PATH.write_text(
        json.dumps(player_accounts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def get_account(user_id: int, full_name: str, username: str | None = None) -> dict:
    account_key = str(user_id)
    account = player_accounts.setdefault(account_key, empty_account(user_id, full_name, username))
    account["full_name"] = full_name
    account["username"] = username
    account.setdefault("money", 0)
    account.setdefault("games_played", 0)
    account.setdefault("wins", 0)
    account.setdefault("losses", 0)
    account.setdefault("inventory", [])
    return account


def player_account(player: Player) -> dict:
    return get_account(player.user_id, player.full_name, player.username)


def account_rank(account: dict) -> str:
    wins = int(account.get("wins", 0))
    money = int(account.get("money", 0))
    if wins >= 10:
        return "Легенда города"
    if wins >= 5:
        return "Серый кардинал"
    if wins >= 2:
        return "Опытный игрок"
    if money >= 500:
        return "Владелец чемодана"
    return "Новичок"


def callback_data(game: Game, action: str, target_id: int | None = None) -> str:
    parts = ["m", game.game_id, action]
    if target_id is not None:
        parts.append(str(target_id))
    return ":".join(parts)


def parse_callback(data: str) -> tuple[Game | None, str | None, int | None]:
    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "m":
        return None, None, None

    game = games_by_id.get(parts[1])
    action = parts[2]
    try:
        target_id = int(parts[3]) if len(parts) > 3 else None
    except ValueError:
        return None, None, None
    return game, action, target_id


def chunked_buttons(buttons: list[InlineKeyboardButton], size: int = 2) -> list[list[InlineKeyboardButton]]:
    return [buttons[index : index + size] for index in range(0, len(buttons), size)]


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👤 Профиль", callback_data="menu:profile"),
                InlineKeyboardButton(text="🛒 Магазин", callback_data="menu:shop"),
            ],
            [
                InlineKeyboardButton(text="💎 Донат", callback_data="menu:donate"),
                InlineKeyboardButton(text="📣 Тгк Бота", callback_data="menu:channel"),
            ],
        ]
    )


def shop_keyboard(account: dict) -> InlineKeyboardMarkup:
    inventory = set(account.get("inventory", []))
    rows: list[list[InlineKeyboardButton]] = []
    for item_id, item in SHOP_ITEMS.items():
        if item_id in inventory:
            text = f"✅ {item['title']}"
            callback = f"menu:owned:{item_id}"
        else:
            text = f"💰 {item['title']} - {item['price']}"
            callback = f"menu:buy:{item_id}"
        rows.append([InlineKeyboardButton(text=text, callback_data=callback)])
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main")],
        ]
    )


def channel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📣 Перейти в ТГК", url=bot_channel_url())],
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu:main")],
        ]
    )


def menu_main_text() -> str:
    return (
        "🎩 <b>Меню мафии</b>\n\n"
        "Добро пожаловать в личный кабинет города.\n"
        "Здесь можно посмотреть профиль, баланс, магазин, донаты и канал бота.\n\n"
        "Выберите раздел ниже."
    )


def profile_text(user_id: int, full_name: str, username: str | None = None) -> str:
    account = get_account(user_id, full_name, username)
    inventory = account.get("inventory", [])
    inventory_text = ", ".join(SHOP_ITEMS[item_id]["title"] for item_id in inventory if item_id in SHOP_ITEMS)
    if not inventory_text:
        inventory_text = "Пока пусто"

    games_played = int(account.get("games_played", 0))
    wins = int(account.get("wins", 0))
    winrate = round(wins / games_played * 100) if games_played else 0

    return (
        "👤 <b>Профиль игрока</b>\n\n"
        f"🆔 ID профиля: <code>{user_id}</code>\n"
        f"🎭 Имя: <b>{html.escape(full_name)}</b>\n"
        f"💵 Деньги: <b>{int(account.get('money', 0))}</b>\n"
        f"🏷️ Ранг: <b>{account_rank(account)}</b>\n\n"
        "📊 <b>Статистика</b>\n"
        f"🎲 Игр сыграно: <b>{games_played}</b>\n"
        f"🏆 Побед: <b>{wins}</b>\n"
        f"📈 Винрейт: <b>{winrate}%</b>\n\n"
        f"🎒 Инвентарь: {html.escape(inventory_text)}"
    )


def shop_text(account: dict) -> str:
    lines = [
        "🛒 <b>Магазин</b>",
        "",
        f"💵 Ваш баланс: <b>{int(account.get('money', 0))}</b>",
        "",
        "Покупайте косметические предметы за победные деньги.",
        "",
    ]
    inventory = set(account.get("inventory", []))
    for item_id, item in SHOP_ITEMS.items():
        status = "куплено" if item_id in inventory else f"{item['price']} денег"
        lines.append(f"• <b>{item['title']}</b> - {status}")
        lines.append(f"  {html.escape(item['description'])}")
    return "\n".join(lines)


def donate_text() -> str:
    return (
        "💎 <b>Донаты</b>\n\n"
        "Этот раздел пока в разработке.\n"
        "Позже здесь появятся наборы поддержки, бонусы и красивые предметы для профиля.\n\n"
        "Сейчас это просто шаблон, чтобы страница уже была готова под будущую настройку."
    )


def channel_text() -> str:
    return (
        "📣 <b>ТГК бота</b>\n\n"
        "Здесь будет канал с новостями, обновлениями и анонсами игр.\n"
        "Нажмите кнопку ниже, чтобы перейти."
    )


def lobby_keyboard(game: Game) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎮 Войти в игру", callback_data=callback_data(game, "join"))],
            [InlineKeyboardButton(text="▶️ Начать игру", callback_data=callback_data(game, "start"))],
            [InlineKeyboardButton(text="✖️ Отменить", callback_data=callback_data(game, "cancel"))],
        ]
    )


def private_join_keyboard(game: Game) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎮 Войти в игру", callback_data=callback_data(game, "join"))],
        ]
    )


def open_bot_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Открыть бота", url=url)],
        ]
    )


async def join_deep_link(bot: Bot, game: Game) -> str:
    me = await bot.get_me()
    return f"https://t.me/{me.username}?start=join_{game.game_id}"


def target_keyboard(game: Game, action: str, actor_id: int | None = None) -> InlineKeyboardMarkup:
    buttons = []
    for player in game.alive_players:
        if action in {"kill", "block", "check"} and player.user_id == actor_id:
            continue
        if action == "kill" and player.role in {Role.MAFIA, Role.MISTRESS}:
            continue

        buttons.append(
            InlineKeyboardButton(
                text=player.label,
                callback_data=callback_data(game, action, player.user_id),
            )
        )

    if action == "kill":
        buttons.append(
            InlineKeyboardButton(
                text="🌙 Никого не убивать",
                callback_data=callback_data(game, "skip_kill"),
            )
        )

    return InlineKeyboardMarkup(inline_keyboard=chunked_buttons(buttons))


def vote_keyboard(game: Game) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=player.label,
            callback_data=callback_data(game, "vote", player.user_id),
        )
        for player in game.alive_players
    ]
    buttons.append(
        InlineKeyboardButton(
            text="⏭️ Пропустить голосование",
            callback_data=callback_data(game, "vote", SKIP_VOTE_ID),
        )
    )
    return InlineKeyboardMarkup(inline_keyboard=chunked_buttons(buttons))


def lobby_text(game: Game) -> str:
    players = "\n".join(
        f"{index}. {player.mention}"
        for index, player in enumerate(game.players.values(), start=1)
    )
    if not players:
        players = "Пока никого нет."

    return (
        "🎲 <b>Открыта комната для игры в мафию</b>\n\n"
        f"👥 Игроков: <b>{len(game.players)}</b>/{MIN_PLAYERS} минимум\n\n"
        f"{players}\n\n"
        "🤖 Перед входом каждый игрок должен написать боту /start в личные сообщения."
    )


def role_pool(player_count: int) -> list[Role]:
    if player_count < MIN_PLAYERS:
        raise ValueError("Not enough players")

    if player_count == 2:
        roles = [Role.MAFIA, Role.SHERIFF]
    elif player_count == 3:
        roles = [Role.MAFIA, Role.SHERIFF, Role.DOCTOR]
    elif player_count == 4:
        roles = [Role.MAFIA, Role.SHERIFF, Role.DOCTOR, Role.CITIZEN]
    elif player_count < 9:
        roles = [Role.MAFIA, Role.SHERIFF, Role.DOCTOR, Role.MISTRESS]
    else:
        roles = [Role.MAFIA, Role.MAFIA, Role.SHERIFF, Role.DOCTOR, Role.MISTRESS]

    roles.extend([Role.CITIZEN] * (player_count - len(roles)))
    random.shuffle(roles)
    return roles


def alive_role_ids(game: Game, role: Role) -> set[int]:
    return {
        player.user_id
        for player in game.alive_players
        if player.role == role
    }


def mafia_voter_ids(game: Game) -> set[int]:
    return {
        player.user_id
        for player in game.alive_mafia_team
        if player.role == Role.MAFIA or game.alive_mafia
    }


def kill_keyboard_available(game: Game) -> bool:
    return any(
        player.role not in {Role.MAFIA, Role.MISTRESS}
        for player in game.alive_players
    )


def active_night_roles(game: Game) -> list[Role]:
    roles: list[Role] = []
    if game.alive_mafia and kill_keyboard_available(game):
        roles.append(Role.MAFIA)
    if alive_role_ids(game, Role.SHERIFF):
        roles.append(Role.SHERIFF)
    if alive_role_ids(game, Role.DOCTOR):
        roles.append(Role.DOCTOR)
    if alive_role_ids(game, Role.MISTRESS):
        roles.append(Role.MISTRESS)
    return roles


def role_move_text(role: Role, done: bool = False) -> str:
    verb = "сделала" if role in {Role.MAFIA, Role.MISTRESS} else "сделал"
    title = {
        Role.MAFIA: "🕶️ Мафия",
        Role.SHERIFF: "🕵️ Шериф",
        Role.DOCTOR: "💊 Доктор",
        Role.MISTRESS: "💋 Любовница",
    }[role]
    if done:
        return f"{title} {verb} свой ход."
    return f"{title} делает свой ход."


def role_move_done(game: Game, role: Role) -> bool:
    if role == Role.MAFIA:
        return mafia_voter_ids(game).issubset(game.mafia_votes)
    if role == Role.SHERIFF:
        return alive_role_ids(game, Role.SHERIFF).issubset(game.sheriff_checks)
    if role == Role.DOCTOR:
        return alive_role_ids(game, Role.DOCTOR).issubset(game.doctor_saves)
    if role == Role.MISTRESS:
        return alive_role_ids(game, Role.MISTRESS).issubset(game.mistress_blocks)
    return True


async def announce_active_night_roles(bot: Bot, game: Game) -> None:
    roles = active_night_roles(game)
    if not roles:
        return

    lines = ["🌙 <b>Ходы активных ролей</b>"]
    lines.extend(role_move_text(role) for role in roles)
    await bot.send_message(game.chat_id, "\n".join(lines))


async def announce_completed_night_roles(bot: Bot, game: Game) -> None:
    for role in active_night_roles(game):
        if role not in game.announced_done_roles and role_move_done(game, role):
            game.announced_done_roles.add(role)
            message_id = game.night_role_message_ids.pop(role, None)
            if message_id is not None:
                try:
                    await bot.delete_message(game.chat_id, message_id)
                except (TelegramBadRequest, TelegramForbiddenError) as error:
                    logging.warning(
                        "Could not delete night role message in %s: %s",
                        game.chat_id,
                        error,
                    )
            await bot.send_message(game.chat_id, role_move_text(role, done=True))


def night_action_role(action: str) -> Role | None:
    if action in {"kill", "skip_kill"}:
        return Role.MAFIA
    if action == "check":
        return Role.SHERIFF
    if action == "heal":
        return Role.DOCTOR
    if action == "block":
        return Role.MISTRESS
    return None


async def send_night_role_action(bot: Bot, game: Game, role: Role) -> None:
    message = await bot.send_message(game.chat_id, role_move_text(role))
    game.night_role_message_ids[role] = message.message_id

    for player in game.alive_players:
        if role == Role.MAFIA and player.role in {Role.MAFIA, Role.MISTRESS}:
            await send_private_action(
                bot,
                player,
                "🌙 <b>Ночь.</b>\n🕶️ Выберите жертву мафии или пропустите убийство.",
                target_keyboard(game, "kill", actor_id=player.user_id),
            )
        elif role == Role.SHERIFF and player.role == Role.SHERIFF:
            await send_private_action(
                bot,
                player,
                "🌙 <b>Ночь.</b>\n🕵️ Кого проверить?",
                target_keyboard(game, "check", actor_id=player.user_id),
            )
        elif role == Role.DOCTOR and player.role == Role.DOCTOR:
            await send_private_action(
                bot,
                player,
                "🌙 <b>Ночь.</b>\n💊 Кого лечить?",
                target_keyboard(game, "heal", actor_id=player.user_id),
            )
        elif role == Role.MISTRESS and player.role == Role.MISTRESS:
            await send_private_action(
                bot,
                player,
                "🌙 <b>Второе пробуждение.</b>\n💋 Кого заблокировать?",
                target_keyboard(game, "block", actor_id=player.user_id),
            )


async def start_next_night_role(bot: Bot, game: Game) -> None:
    for role in active_night_roles(game):
        if not role_move_done(game, role):
            game.current_night_role = role
            await send_night_role_action(bot, game, role)
            return

    game.current_night_role = None
    if night_ready(game):
        await resolve_night(bot, game)


def night_ready(game: Game) -> bool:
    if not game.alive_mafia:
        return True

    mafia_voters = mafia_voter_ids(game)
    sheriff_ids = alive_role_ids(game, Role.SHERIFF)
    doctor_ids = alive_role_ids(game, Role.DOCTOR)
    mistress_ids = alive_role_ids(game, Role.MISTRESS)

    return (
        mafia_voters.issubset(game.mafia_votes)
        and sheriff_ids.issubset(game.sheriff_checks)
        and doctor_ids.issubset(game.doctor_saves)
        and mistress_ids.issubset(game.mistress_blocks)
    )


def most_voted(votes: dict[int, int]) -> tuple[int | None, bool]:
    if not votes:
        return None, False

    counts: dict[int, int] = {}
    for target_id in votes.values():
        counts[target_id] = counts.get(target_id, 0) + 1

    best_count = max(counts.values())
    leaders = [target_id for target_id, count in counts.items() if count == best_count]
    if len(leaders) > 1:
        return random.choice(leaders), True
    return leaders[0], False


async def safe_edit_lobby(bot: Bot, game: Game) -> None:
    if game.lobby_message_id is None:
        return

    await edit_lobby_message(
        bot,
        game,
        lobby_text(game),
        reply_markup=lobby_keyboard(game),
    )


async def edit_lobby_message(
    bot: Bot,
    game: Game,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if game.lobby_message_id is None:
        return

    image_path = PHASE_IMAGES.get("lobby")
    try:
        if image_path is not None and image_path.exists():
            await bot.edit_message_caption(
                chat_id=game.chat_id,
                message_id=game.lobby_message_id,
                caption=text,
                reply_markup=reply_markup,
            )
            return

        await bot.edit_message_text(
            chat_id=game.chat_id,
            message_id=game.lobby_message_id,
            text=text,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest:
        try:
            await bot.edit_message_text(
                chat_id=game.chat_id,
                message_id=game.lobby_message_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramBadRequest:
            pass


def cancel_lobby_timeout_task(game: Game) -> None:
    if game.lobby_cancel_task is not None and not game.lobby_cancel_task.done():
        game.lobby_cancel_task.cancel()
    game.lobby_cancel_task = None


async def cancel_lobby_after_timeout(bot: Bot, game: Game, game_id: str) -> None:
    try:
        await asyncio.sleep(LOBBY_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        return

    if (
        game.status != "lobby"
        or active_games_by_chat.get(game.chat_id) is not game
        or games_by_id.get(game_id) is not game
        or len(game.players) >= MIN_PLAYERS
    ):
        if game.lobby_cancel_task is asyncio.current_task():
            game.lobby_cancel_task = None
        return

    game.status = "finished"
    active_games_by_chat.pop(game.chat_id, None)
    games_by_id.pop(game_id, None)
    game.lobby_cancel_task = None
    await edit_lobby_message(
        bot,
        game,
        (
            "⌛ <b>Комната отменена</b>\n\n"
            "За 5 минут не набралось нужное количество игроков."
        ),
    )


def winning_players(game: Game, winner_side: str) -> list[Player]:
    if winner_side == "town":
        return [
            player
            for player in game.players.values()
            if player.role not in {Role.MAFIA, Role.MISTRESS}
        ]
    if winner_side == "mafia":
        return [
            player
            for player in game.players.values()
            if player.role in {Role.MAFIA, Role.MISTRESS}
        ]
    return []


async def reward_winners(bot: Bot, game: Game, winners: list[Player]) -> None:
    winner_ids = {player.user_id for player in winners}
    async with accounts_lock:
        for player in game.players.values():
            account = player_account(player)
            account["games_played"] = int(account.get("games_played", 0)) + 1
            if player.user_id in winner_ids:
                account["wins"] = int(account.get("wins", 0)) + 1
                account["money"] = int(account.get("money", 0)) + WIN_REWARD
            else:
                account["losses"] = int(account.get("losses", 0)) + 1
        save_accounts()

    for player in winners:
        account = player_account(player)
        try:
            await bot.send_message(
                player.user_id,
                (
                    "🏆 <b>Победа!</b>\n\n"
                    f"💵 Вам начислено: <b>+{WIN_REWARD}</b>\n"
                    f"💰 Баланс: <b>{int(account.get('money', 0))}</b>\n\n"
                    "Откройте /menu, чтобы посмотреть профиль или магазин."
                ),
            )
        except TelegramForbiddenError:
            pass


async def finish_game(bot: Bot, game: Game, winner_text: str, winner_side: str) -> None:
    game.status = "finished"
    cancel_lobby_timeout_task(game)
    await set_night_chat_mute(bot, game, muted=False)
    active_games_by_chat.pop(game.chat_id, None)
    games_by_id.pop(game.game_id, None)

    winners = winning_players(game, winner_side)
    await reward_winners(bot, game, winners)
    winners_text = "\n".join(f"🏆 {player.mention}" for player in winners)
    if not winners_text:
        winners_text = "Победителей не найдено."

    roles = "\n".join(
        f"{player.mention} - <b>{player.role.title}</b>"
        for player in game.players.values()
        if player.role is not None
    )
    await bot.send_message(
        game.chat_id,
        (
            "🏁 <b>Игра окончена!</b>\n\n"
            f"{winner_text}\n\n"
            f"🏆 <b>Победители:</b>\n{winners_text}\n\n"
            f"💵 Награда: <b>+{WIN_REWARD}</b> каждому победителю.\n\n"
            f"🎭 <b>Роли:</b>\n{roles}"
        ),
    )


async def check_win(bot: Bot, game: Game) -> bool:
    if not game.alive_mafia:
        await finish_game(bot, game, "Победили мирные жители.", "town")
        return True

    if (
        game.two_player_day_after_skip
        and game.status in {"day", "discussion", "voting"}
        and len(game.alive_players) == 2
        and len(game.alive_mafia_team) == 1
        and len(game.alive_town) == 1
    ):
        return False

    if len(game.alive_mafia_team) >= len(game.alive_town):
        await finish_game(bot, game, "Победила мафия.", "mafia")
        return True

    return False


async def send_private_action(
    bot: Bot,
    player: Player,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await bot.send_message(player.user_id, text, reply_markup=keyboard)
    except TelegramForbiddenError:
        pass


async def send_phase_message(
    bot: Bot,
    chat_id: int,
    phase: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    image_path = PHASE_IMAGES.get(phase)
    if image_path is not None and image_path.exists():
        return await bot.send_photo(
            chat_id,
            FSInputFile(image_path),
            caption=text,
            reply_markup=reply_markup,
        )

    return await bot.send_message(chat_id, text, reply_markup=reply_markup)


async def send_menu_message(
    bot: Bot,
    chat_id: int,
    page: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    image_path = MENU_IMAGES.get(page)
    if image_path is not None and image_path.exists():
        return await bot.send_photo(
            chat_id,
            FSInputFile(image_path),
            caption=text,
            reply_markup=reply_markup,
        )

    return await bot.send_message(chat_id, text, reply_markup=reply_markup)


async def edit_menu_message(
    callback: CallbackQuery,
    bot: Bot,
    page: str,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if callback.message is None:
        await send_menu_message(bot, callback.from_user.id, page, text, reply_markup)
        return

    image_path = MENU_IMAGES.get(page)
    try:
        if image_path is not None and image_path.exists():
            await callback.message.edit_media(
                media=InputMediaPhoto(media=FSInputFile(image_path), caption=text),
                reply_markup=reply_markup,
            )
            return

        if callback.message.photo:
            await callback.message.delete()
            await send_menu_message(bot, callback.from_user.id, page, text, reply_markup)
            return

        await callback.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        await send_menu_message(bot, callback.from_user.id, page, text, reply_markup)


def muted_chat_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
        can_react_to_messages=False,
    )


def default_open_chat_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_notes=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_react_to_messages=True,
        can_invite_users=True,
    )


async def set_night_chat_mute(bot: Bot, game: Game, muted: bool) -> bool:
    try:
        if muted:
            if game.original_chat_permissions is None:
                chat = await bot.get_chat(game.chat_id)
                game.original_chat_permissions = chat.permissions
            await bot.set_chat_permissions(
                chat_id=game.chat_id,
                permissions=muted_chat_permissions(),
            )
        else:
            await bot.set_chat_permissions(
                chat_id=game.chat_id,
                permissions=game.original_chat_permissions or default_open_chat_permissions(),
            )
        return True
    except (TelegramBadRequest, TelegramForbiddenError) as error:
        logging.warning("Could not update chat permissions for %s: %s", game.chat_id, error)
        return False


async def start_night(bot: Bot, game: Game) -> None:
    game.status = "night"
    game.round_no += 1
    game.mafia_votes.clear()
    game.sheriff_checks.clear()
    game.doctor_saves.clear()
    game.mistress_blocks.clear()
    game.day_votes.clear()
    game.two_player_day_after_skip = False
    game.announced_done_roles.clear()
    game.night_role_message_ids.clear()
    game.current_night_role = None

    chat_muted = await set_night_chat_mute(bot, game, muted=True)
    await send_phase_message(
        bot,
        game.chat_id,
        "night",
        (
            f"🌙 <b>Настала ночь, город засыпает...</b>\n"
            f"Ночь {game.round_no}. 🤫 Говорить в чате нельзя, активные роли получают действия в личных сообщениях."
        ),
    )
    if not chat_muted:
        await bot.send_message(
            game.chat_id,
            "Не удалось запретить сообщения на ночь. Дайте боту права администратора на управление чатом.",
        )

    if not game.alive_mafia:
        await check_win(bot, game)
        return

    await start_next_night_role(bot, game)


async def resolve_night(bot: Bot, game: Game) -> None:
    if game.status != "night":
        return

    game.current_night_role = None
    block_target = next(iter(game.mistress_blocks.values()), None)
    blocked_ids = {block_target} if block_target is not None else set()

    effective_mafia_votes = {
        voter_id: target_id
        for voter_id, target_id in game.mafia_votes.items()
        if target_id is not None
        and voter_id not in blocked_ids
        and game.players[voter_id].is_alive
    }
    has_unblocked_mafia = any(
        player.user_id in effective_mafia_votes
        for player in game.alive_mafia
        if player.user_id not in blocked_ids
    )
    kill_target, kill_tie = most_voted(effective_mafia_votes)
    if not has_unblocked_mafia:
        kill_target = None
    unblocked_mafia_ids = {
        player.user_id
        for player in game.alive_mafia
        if player.user_id not in blocked_ids
    }
    game.two_player_day_after_skip = (
        len(game.alive_players) == 2
        and bool(unblocked_mafia_ids)
        and unblocked_mafia_ids.issubset(game.mafia_votes)
        and all(game.mafia_votes.get(player_id) is None for player_id in unblocked_mafia_ids)
    )

    doctor_target = next(iter(game.doctor_saves.values()), None)
    doctor_player = next(iter([player for player in game.alive_players if player.role == Role.DOCTOR]), None)
    if doctor_player and doctor_player.user_id in blocked_ids:
        doctor_target = None

    killed_player: Player | None = None
    protected_by_mistress = kill_target is not None and kill_target == block_target
    protected_by_doctor = kill_target is not None and kill_target == doctor_target
    if kill_target is not None and not protected_by_mistress and not protected_by_doctor:
        killed_player = game.players[kill_target]
        killed_player.is_alive = False

    game.status = "day"
    await set_night_chat_mute(bot, game, muted=False)

    day_lines = [
        "🌅 <b>Настало утро, город просыпается...</b>",
        f"☀️ <b>День {game.round_no}</b>",
    ]
    if killed_player:
        day_lines.append(f"🪦 Ночью погибает {killed_player.mention}.")
    elif kill_target is None:
        day_lines.append("🕊️ Ночью никто не погиб.")
    else:
        day_lines.append("🛡️ Ночью жертва выжила.")

    if kill_tie and kill_target is not None:
        day_lines.append("🎲 Голоса мафии разделились, цель была выбрана случайно среди лидеров.")

    await send_phase_message(bot, game.chat_id, "morning", "\n".join(day_lines))

    if await check_win(bot, game):
        return

    await start_discussion(bot, game)


async def start_discussion(bot: Bot, game: Game) -> None:
    game.status = "discussion"
    await send_phase_message(
        bot,
        game.chat_id,
        "discussion",
        (
            "💬 <b>Обсуждение</b>\n"
            "У города есть 1 минута, чтобы обсудить факты, версии и подозрения.\n"
            "🗳️ После обсуждения начнется голосование."
        ),
    )
    asyncio.create_task(finish_discussion_after_timeout(bot, game, game.round_no))


async def finish_discussion_after_timeout(bot: Bot, game: Game, round_no: int) -> None:
    await asyncio.sleep(DISCUSSION_SECONDS)
    if (
        games_by_id.get(game.game_id) is not game
        or game.status != "discussion"
        or game.round_no != round_no
    ):
        return

    try:
        await start_voting(bot, game)
    except Exception:
        logging.exception("Could not start voting after discussion for game %s", game.game_id)


async def start_voting(bot: Bot, game: Game) -> None:
    game.status = "voting"
    await send_phase_message(
        bot,
        game.chat_id,
        "vote",
        "🗳️ <b>Голосование началось</b>\nГород должен сделать выбор.",
    )
    message = await bot.send_message(
        game.chat_id,
        (
            "Выберите игрока, которого хотите выгнать."
        ),
        reply_markup=vote_keyboard(game),
    )
    game.vote_message_id = message.message_id


async def resolve_day_vote(bot: Bot, game: Game) -> None:
    if game.status != "voting":
        return

    target_id, tie = most_voted(game.day_votes)
    if target_id is None:
        await bot.send_message(game.chat_id, "🕊️ Голосов нет. День заканчивается без изгнания.")
    elif target_id == SKIP_VOTE_ID:
        await bot.send_message(game.chat_id, "🕊️ Город решил никого не выгонять. День заканчивается без изгнания.")
    elif tie:
        await bot.send_message(game.chat_id, "⚖️ Голоса разделились. Никого не выгнали.")
    else:
        eliminated = game.players[target_id]
        eliminated.is_alive = False
        await bot.send_message(
            game.chat_id,
            f"🚪 По итогам голосования выгнали {eliminated.mention}.",
        )

    if await check_win(bot, game):
        return

    await start_night(bot, game)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    if message.chat.type == ChatType.PRIVATE and message.from_user is not None:
        async with accounts_lock:
            get_account(message.from_user.id, message.from_user.full_name, message.from_user.username)
            save_accounts()

    if message.chat.type == ChatType.PRIVATE and command.args:
        action, _, game_id = command.args.partition("_")
        game = games_by_id.get(game_id)
        if action == "join" and game is not None:
            if game.status != "lobby":
                await message.answer("Набор в эту игру уже закрыт.")
                return
            if message.from_user and message.from_user.id in game.players:
                await message.answer("Вы уже в игре.")
                return

            await message.answer(
                "Нажмите кнопку ниже, чтобы войти в игру.",
                reply_markup=private_join_keyboard(game),
            )
            return

    await message.answer(
        "👋 Привет! Я бот для игры в мафию.\n\n"
        "🎲 Добавьте меня в группу и напишите /mafia, чтобы открыть комнату.\n"
        "🎩 В личных сообщениях доступно меню: /menu."
    )


@router.message(Command("menu"))
async def cmd_menu(message: Message, bot: Bot) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Меню доступно в личных сообщениях с ботом.")
        return
    if message.from_user is None:
        return

    async with accounts_lock:
        get_account(message.from_user.id, message.from_user.full_name, message.from_user.username)
        save_accounts()

    await send_menu_message(
        bot,
        message.chat.id,
        "main",
        menu_main_text(),
        reply_markup=menu_keyboard(),
    )


def should_delete_night_message(message: Message) -> bool:
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return False

    game = active_games_by_chat.get(message.chat.id)
    if game is None or game.status != "night":
        return False

    if message.text and message.text.startswith("/force_night"):
        return False

    return True


@router.message(should_delete_night_message)
async def delete_night_group_message(message: Message) -> None:
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError) as error:
        logging.warning("Could not delete night message in %s: %s", message.chat.id, error)


def should_delete_dead_player_message(message: Message) -> bool:
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return False
    if message.from_user is None:
        return False

    game = active_games_by_chat.get(message.chat.id)
    if game is None or game.status not in {"day", "discussion", "voting"}:
        return False

    player = game.players.get(message.from_user.id)
    return player is not None and not player.is_alive


@router.message(should_delete_dead_player_message)
async def delete_dead_player_message(message: Message) -> None:
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError) as error:
        logging.warning("Could not delete dead player message in %s: %s", message.chat.id, error)


@router.message(Command("mafia", "newgame"))
async def cmd_mafia(message: Message, bot: Bot) -> None:
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.answer("Игру нужно запускать в группе.")
        return

    if message.chat.id in active_games_by_chat:
        await message.answer("В этом чате уже есть активная игра.")
        return

    game = Game(
        game_id=uuid.uuid4().hex[:8],
        chat_id=message.chat.id,
        creator_id=message.from_user.id,
    )
    active_games_by_chat[game.chat_id] = game
    games_by_id[game.game_id] = game

    sent = await send_phase_message(
        bot,
        game.chat_id,
        "lobby",
        lobby_text(game),
        reply_markup=lobby_keyboard(game),
    )
    game.lobby_message_id = sent.message_id
    game.lobby_cancel_task = asyncio.create_task(cancel_lobby_after_timeout(bot, game, game.game_id))


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    game = active_games_by_chat.get(message.chat.id)
    if game is None:
        await message.answer("В этом чате нет активной игры.")
        return

    alive = ", ".join(player.safe_label for player in game.alive_players)
    await message.answer(
        f"Статус: <b>{game.status}</b>\n"
        f"Раунд: <b>{game.round_no}</b>\n"
        f"Живые игроки: {alive}"
    )


@router.message(Command("force_night"))
async def cmd_force_night(message: Message, bot: Bot) -> None:
    game = active_games_by_chat.get(message.chat.id)
    if game is None or game.status != "night":
        await message.answer("Сейчас нет ночи, которую можно завершить.")
        return
    if message.from_user.id != game.creator_id:
        await message.answer("Завершить ночь вручную может только создатель комнаты.")
        return

    await message.answer("Ночь завершается вручную.")
    await resolve_night(bot, game)


@router.callback_query(F.data.startswith("menu:"))
async def menu_callback(callback: CallbackQuery, bot: Bot) -> None:
    if callback.message and callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Меню работает только в личных сообщениях.", show_alert=True)
        return

    user = callback.from_user
    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "main"

    async with accounts_lock:
        account = get_account(user.id, user.full_name, user.username)

        if action == "buy":
            item_id = parts[2] if len(parts) > 2 else ""
            item = SHOP_ITEMS.get(item_id)
            if item is None:
                await callback.answer("Такого товара нет.", show_alert=True)
                return

            inventory = account.setdefault("inventory", [])
            if item_id in inventory:
                await callback.answer("Этот предмет уже куплен.")
                return

            price = int(item["price"])
            money = int(account.get("money", 0))
            if money < price:
                await callback.answer(
                    f"Не хватает денег. Нужно {price}, у вас {money}.",
                    show_alert=True,
                )
                return

            account["money"] = money - price
            inventory.append(item_id)
            save_accounts()
            text = shop_text(account)
            keyboard = shop_keyboard(account)
            await callback.answer("Покупка готова.")
        elif action == "profile":
            save_accounts()
            text = profile_text(user.id, user.full_name, user.username)
            keyboard = menu_back_keyboard()
            page = "profile"
            await edit_menu_message(callback, bot, page, text, keyboard)
            return
        elif action == "shop":
            save_accounts()
            text = shop_text(account)
            keyboard = shop_keyboard(account)
            await callback.answer()
        elif action == "donate":
            save_accounts()
            text = donate_text()
            keyboard = menu_back_keyboard()
            page = "donate"
            await edit_menu_message(callback, bot, page, text, keyboard)
            await callback.answer()
            return
        elif action == "channel":
            save_accounts()
            text = channel_text()
            keyboard = channel_keyboard()
            page = "channel"
            await edit_menu_message(callback, bot, page, text, keyboard)
            await callback.answer()
            return
        elif action == "owned":
            await callback.answer("Этот предмет уже есть в инвентаре.")
            return
        else:
            save_accounts()
            text = menu_main_text()
            keyboard = menu_keyboard()
            page = "main"
            await edit_menu_message(callback, bot, page, text, keyboard)
            await callback.answer()
            return

    await edit_menu_message(callback, bot, "shop", text, keyboard)


@router.callback_query(F.data.startswith("m:"))
async def game_callback(callback: CallbackQuery, bot: Bot) -> None:
    game, action, target_id = parse_callback(callback.data or "")
    if game is None or action is None:
        await callback.answer("Эта кнопка уже неактуальна.", show_alert=True)
        return

    user = callback.from_user
    player = game.players.get(user.id)

    if action == "join":
        if game.status != "lobby":
            await callback.answer("Набор уже закрыт.", show_alert=True)
            return
        if user.id in game.players:
            await callback.answer("Вы уже в игре.")
            return

        try:
            await bot.send_message(user.id, "🎮 Вы присоединились к комнате мафии.")
        except TelegramForbiddenError:
            join_url = await join_deep_link(bot, game)
            await callback.answer(
                "Откройте личный чат с ботом и нажмите там «Войти в игру».",
                url=join_url,
                show_alert=True,
            )
            if callback.message:
                await callback.message.answer(
                    f"{html.escape(user.full_name)}, откройте личный чат с ботом и нажмите «Войти в игру».",
                    reply_markup=open_bot_keyboard(join_url),
                )
            return

        game.players[user.id] = Player(
            user_id=user.id,
            full_name=user.full_name,
            username=user.username,
        )
        await safe_edit_lobby(bot, game)
        await callback.answer("Вы вошли в игру.")
        return

    if action == "cancel":
        if user.id != game.creator_id:
            await callback.answer("Отменить может только создатель комнаты.", show_alert=True)
            return
        cancel_lobby_timeout_task(game)
        active_games_by_chat.pop(game.chat_id, None)
        games_by_id.pop(game.game_id, None)
        game.status = "finished"
        await edit_lobby_message(bot, game, "Комната отменена.")
        await callback.answer("Игра отменена.")
        return

    if action == "start":
        if game.status != "lobby":
            await callback.answer("Игра уже началась.", show_alert=True)
            return
        if user.id != game.creator_id:
            await callback.answer("Начать может только создатель комнаты.", show_alert=True)
            return
        if len(game.players) < MIN_PLAYERS:
            await callback.answer(f"Нужно минимум {MIN_PLAYERS} игрока.", show_alert=True)
            return

        cancel_lobby_timeout_task(game)
        roles = role_pool(len(game.players))
        for player, role in zip(game.players.values(), roles, strict=True):
            player.role = role
            await bot.send_message(
                player.user_id,
                f"🎭 Ваша роль: <b>{role.title}</b>\n\n{role.private_description}",
            )

        await edit_lobby_message(
            bot,
            game,
            (
                "🎬 <b>Игра началась!</b>\n"
                f"👥 Игроков: <b>{len(game.players)}</b>.\n"
                "🎭 Роли отправлены в личные сообщения. Город готовится к первой ночи."
            ),
        )
        await callback.answer("Игра началась.")
        await start_night(bot, game)
        return

    if player is None:
        await callback.answer("Вы не участвуете в этой игре.", show_alert=True)
        return
    if not player.is_alive:
        await callback.answer("Вы уже выбыли из игры.", show_alert=True)
        return

    if action in {"kill", "skip_kill", "check", "heal", "block"}:
        if game.status != "night":
            await callback.answer("Сейчас не ночь.", show_alert=True)
            return
        expected_role = night_action_role(action)
        if expected_role != game.current_night_role:
            current = role_move_text(game.current_night_role) if game.current_night_role else "Сейчас нет активного хода."
            await callback.answer(
                f"Сейчас не ваш ход. {current}",
                show_alert=True,
            )
            return
        if action != "skip_kill" and (
            target_id is None
            or target_id not in game.players
            or not game.players[target_id].is_alive
        ):
            await callback.answer("Цель недоступна.", show_alert=True)
            return

        if action in {"kill", "skip_kill"}:
            if player.role not in {Role.MAFIA, Role.MISTRESS}:
                await callback.answer("Это действие доступно только мафии.", show_alert=True)
                return
            game.mafia_votes[user.id] = target_id if action == "kill" else None
            await callback.answer(
                "Цель мафии выбрана." if action == "kill" else "Мафия решила никого не убивать."
            )

        elif action == "check":
            if player.role != Role.SHERIFF:
                await callback.answer("Проверять может только шериф.", show_alert=True)
                return
            game.sheriff_checks[user.id] = target_id
            checked = game.players[target_id]
            result = "мафия" if checked.role == Role.MAFIA else "не мафия"
            await bot.send_message(
                user.id,
                f"🕵️ Результат проверки: {checked.safe_label} - <b>{result}</b>.",
            )
            await callback.answer("Проверка принята.")

        elif action == "heal":
            if player.role != Role.DOCTOR:
                await callback.answer("Лечить может только доктор.", show_alert=True)
                return
            game.doctor_saves[user.id] = target_id
            await callback.answer("Лечение принято.")

        elif action == "block":
            if player.role != Role.MISTRESS:
                await callback.answer("Блокировать может только любовница.", show_alert=True)
                return
            game.mistress_blocks[user.id] = target_id
            await callback.answer("Блок принят.")

        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass

        await announce_completed_night_roles(bot, game)
        await start_next_night_role(bot, game)
        return

    if action == "vote":
        if game.status != "voting":
            await callback.answer("Сейчас нет голосования.", show_alert=True)
            return
        if target_id is None or (
            target_id != SKIP_VOTE_ID
            and (target_id not in game.players or not game.players[target_id].is_alive)
        ):
            await callback.answer("Цель недоступна.", show_alert=True)
            return

        game.day_votes[user.id] = target_id
        await callback.answer(
            "Вы пропустили голосование." if target_id == SKIP_VOTE_ID else "Голос принят."
        )

        votes_count = len(game.day_votes)
        alive_count = len(game.alive_players)
        try:
            await bot.edit_message_text(
                chat_id=game.chat_id,
                message_id=game.vote_message_id,
                text=(
                    "🗳️ <b>Голосование началось</b>\n"
                    "Город должен сделать выбор.\n"
                    f"Голосов: <b>{votes_count}</b>/<b>{alive_count}</b>\n"
                    "Выберите игрока, которого хотите выгнать."
                ),
                reply_markup=vote_keyboard(game),
            )
        except TelegramBadRequest:
            pass

        if votes_count >= alive_count:
            await resolve_day_vote(bot, game)
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def main() -> None:
    global player_accounts

    env_path = Path(__file__).with_name(".env")
    load_dotenv(env_path)
    token = os.getenv("BOT_TOKEN")
    if not token or token == "put_your_telegram_bot_token_here":
        raise RuntimeError(f"Set BOT_TOKEN in {env_path}")

    logging.basicConfig(level=logging.INFO)
    player_accounts = load_accounts()

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

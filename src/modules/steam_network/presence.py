from galaxy.api.consts import PresenceState
from galaxy.api.types import UserPresence

from .protocol.consts import EPersonaState
from .protocol.steam_types import ProtoUserInfo

import re
import logging

logger = logging.getLogger(__name__)

MAX_TRANSLATION_ROUNDS = 10


async def presence_from_user_info(user_info: ProtoUserInfo, translations_cache: dict) -> UserPresence:
    if user_info.state == EPersonaState.Online:
        state = PresenceState.Online
    elif user_info.state == EPersonaState.Snooze:
        # In game afk, sitting in the main menu etc. Steam chat and others show this as online/in-game
        state = PresenceState.Online
    elif user_info.state == EPersonaState.Offline:
        state = PresenceState.Offline
    elif user_info.state == EPersonaState.Away:
        state = PresenceState.Away
    elif user_info.state == EPersonaState.Busy:
        state = PresenceState.Away
    else:
        state = PresenceState.Unknown

    game_id = str(user_info.game_id) if user_info.game_id is not None and user_info.game_id != 0 else None

    game_title = user_info.game_name if user_info.game_name is not None and user_info.game_name else None

    status = None
    if user_info.rich_presence is not None:
        status = user_info.rich_presence.get("steam_display")
        if not status:
            status = user_info.rich_presence.get("status")
        if status:
            try:
                numeric_game_id = int(game_id) if game_id is not None else None
                translation_tokens = translations_cache.get(numeric_game_id) if numeric_game_id is not None else None
                if translation_tokens:
                    # A translation can contain further parameters and tokens, so repeat until nothing changes
                    for _ in range(MAX_TRANSLATION_ROUNDS):
                        replaced = False
                        for param, value in user_info.rich_presence.items():
                            if f"%{param.lower()}%" in status.lower():
                                status = re.sub(re.escape(f"%{param}%"), value, status, flags=re.IGNORECASE)
                                replaced = True
                        for token in translation_tokens.tokens:
                            if re.search(rf'{token.name.lower()}(\s|#|%|\Z)', status.lower()):
                                status = re.sub(rf'{re.escape(token.name)}(\s|#|%|\Z)', token.value, status, flags=re.IGNORECASE)
                                replaced = True
                                break
                        status = status.replace("{", " ").replace("}", " ")
                        if not replaced:
                            break
                    else:
                        logger.debug("Unable to resolve rich presence translation")
                        status = None
                elif "#" in status or re.search(r"%.*%", status):
                    logger.debug("Skipping not simple rich presence status")
                    status = None
            except Exception as e:
                logger.info("Unable to translate rich presence due to %r", e)
                status = None

    return UserPresence(
        presence_state=state,
        game_id=game_id,
        game_title=game_title,
        in_game_status=status
    )

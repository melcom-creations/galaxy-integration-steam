from dataclasses import dataclass, fields
from typing import Dict, Optional

from .consts import EPersonaState


@dataclass
class ProtoUserInfo:
    name: Optional[str] = None
    avatar_hash: Optional[str] = None
    state: Optional[EPersonaState] = None
    game_id: Optional[int] = None
    game_name: Optional[str] = None
    rich_presence: Optional[Dict[str, str]] = None

    def update(self, other):
        updated = False
        for field in fields(self):
            new_value = getattr(other, field.name)
            old_value = getattr(self, field.name)
            if new_value is not None:
                if new_value != old_value:
                    setattr(self, field.name, new_value)
                    updated = True
        return updated

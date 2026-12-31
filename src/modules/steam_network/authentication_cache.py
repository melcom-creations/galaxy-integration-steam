from typing import List, Tuple, Dict
from .enums import TwoFactorMethod


class AuthenticationCache:
    """ Cache designed to carry authentication-related information between the websocket and interface code. 

    This 'cache' is not designed to persist in any manner. it's simply a data-storage device. 
    """
    def __init__(self):
       #pairs of Two Factor methods and their any related message if provided. This is not a dict because we prioritize different methods and therefore a sorted list of tuples makes more sense than a dict. 
        self._two_factor_allowed_methods: List[Tuple[TwoFactorMethod, str]] = []

    @property
    def two_factor_allowed_methods(self) -> List[Tuple[TwoFactorMethod, str]]:
        return self._two_factor_allowed_methods

    def update_authentication_cache(self, two_factor_dict: Dict[TwoFactorMethod, str]):
        preferred = (TwoFactorMethod.PhoneConfirm, TwoFactorMethod.PhoneCode, TwoFactorMethod.EmailCode,
                     TwoFactorMethod.Nothing, TwoFactorMethod.Unknown)
        self._two_factor_allowed_methods = sorted(two_factor_dict.items(), key=lambda pair: preferred.index(pair[0]))

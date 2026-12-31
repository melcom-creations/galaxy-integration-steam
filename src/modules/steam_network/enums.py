from typing import Optional, Dict
import enum

import urllib.parse

import os
import pathlib

from .protocol.messages.steammessages_auth_pb2 import EAuthSessionGuardType  # pyright: ignore[reportAttributeAccessIssue]


#a constant. this is the path to the current directory, as a uri. this typically means adding file:/// to the beginning
DIRNAME = pathlib.Path(os.path.dirname(os.path.realpath(__file__))).as_uri()
#another constant. the path to "index.html" relative to the current directory.
WEBPAGE_RELATIVE_PATH = r'/custom_login/index.html'
SIGNED_IN_PAGE_RELATIVE_PATH = '/custom_login/signed_in.html'

#defines the modes we will send to the 'websocket' queue
class AuthCall:

    RSA_AND_LOGIN =     'rsa_login'
    UPDATE_TWO_FACTOR = 'two-factor-update'
    POLL_TWO_FACTOR =   'poll-two-factor'
    TOKEN =              'token'
    QR_BEGIN =           'qr-begin'
    QR_POLL =            'qr-poll'

class QrLoginUri:
    """Addresses at which Galaxy closes the sign-in window and hands over to the plugin."""
    START =    'qr_start_finished'
    APPROVED = 'qr_approved_finished'
    PASSWORD = 'qr_password_finished'

    REGEX = '.*/(' + '|'.join((START, APPROVED, PASSWORD)) + ')$'

class SignedInUri:
    """The page that sums up a finished sign-in, before the window closes."""
    END = 'signed_in_finished'

    REGEX = '.*/' + END + '$'

    @staticmethod
    def start(library: str, saved: str) -> str:
        return DIRNAME + SIGNED_IN_PAGE_RELATIVE_PATH + "?" + urllib.parse.urlencode({"library": library, "saved": saved})

class DisplayUriHelper(enum.Enum):
    LOGIN = 0
    TWO_FACTOR_MAIL = 1
    TWO_FACTOR_MOBILE = 2
    TWO_FACTOR_CONFIRM = 3

    def to_view_string(self) -> Optional[str]:
        if (self == self.TWO_FACTOR_MAIL):
             return "steamguard"
        elif (self == self.TWO_FACTOR_MOBILE):
            return "steamauthenticator"
        elif (self == self.TWO_FACTOR_CONFIRM):
            return "steamauthenticator_confirm"
        elif (self == self.LOGIN):
            return "login"
        else:
            return None


    def GetStartUri(self, errored : bool = False, **kwargs:str) -> str:
        args : Dict[str, str] = {"view": self.to_view_string() or "login"}
        if errored:
            args["errored"] = "true"
        return DIRNAME + WEBPAGE_RELATIVE_PATH + "?" + urllib.parse.urlencode({**kwargs, **args})

    def EndUri(self) -> str:
         if (self == self.TWO_FACTOR_MAIL):
             return 'two_factor_mail_finished'
         elif (self == self.TWO_FACTOR_MOBILE):
             return 'two_factor_mobile_finished'
         elif (self == self.TWO_FACTOR_CONFIRM):
             return 'two_factor_confirm_finished'
         else: #if (self == self.LOGIN):
             return 'login_finished'

    def GetEndUriRegex(self):
        if (self == self.LOGIN):
            return ".*(" + self.EndUri() + "|" + QrLoginUri.START + ").*"
        elif (self != self.TWO_FACTOR_CONFIRM):
            return ".*" + self.EndUri() + ".*"
        else:
            return ".*(" + self.EndUri() + "|" + self.TWO_FACTOR_MAIL.EndUri() + "|" + self.TWO_FACTOR_MOBILE.EndUri() + ").*"

class UserActionRequired(enum.IntEnum):
    NoActionRequired = 0
    NoActionConfirmToken = 1
    NoActionConfirmLogin = 2 #No action required, but we still need to confirm login. New auth workflow requires we poll to get the login info. 
    TwoFactorRequired = 3 #any form of 2FA required. when set, check the related TwoFactorMethod enum for the thing we need to do. 
    TwoFactorExpired = 4
    InvalidAuthData = 5

#We're going to store this in the User Info Cache so we don't need to pass it everywhere. 
#Caution: since this enum is stored in a class that is serialized, removing entries may result in undefined behaviors.
#currently, this enum is not serialized with the rest of the data, but this is something to be mindful of if this ever changes.
class TwoFactorMethod(enum.IntEnum):
    Nothing = 0
    PhoneCode = 1
    EmailCode = 2
    PhoneConfirm = 3
    Unknown = 4 
    #EmailConfirm = 5 #Does not exist? Likely something Steam thought about implementing and decided not to. if that changes, we can support it. 
    

#Steam's names for the ways to confirm a login. Those that aren't listed count as unknown.
GUARD_TYPES = {
    TwoFactorMethod.Nothing: EAuthSessionGuardType.k_EAuthSessionGuardType_None,
    TwoFactorMethod.EmailCode: EAuthSessionGuardType.k_EAuthSessionGuardType_EmailCode,
    TwoFactorMethod.PhoneCode: EAuthSessionGuardType.k_EAuthSessionGuardType_DeviceCode,
    TwoFactorMethod.PhoneConfirm: EAuthSessionGuardType.k_EAuthSessionGuardType_DeviceConfirmation,
}

def to_helpful_string(method:TwoFactorMethod) -> str:
    if (method == TwoFactorMethod.Nothing):
        return "<no two factor method>"
    elif (method == TwoFactorMethod.EmailCode):
        return "email code"
    elif (method == TwoFactorMethod.PhoneCode):
        return "phone code"
    elif (method == TwoFactorMethod.PhoneConfirm):
        return "phone confirmation"
    else: #if TwoFactorMethod.InvalidAuthData or an invalid number
        return "<unknown>"

def to_UserAction(method: TwoFactorMethod) -> UserActionRequired:
    if (method == TwoFactorMethod.Nothing):
        return UserActionRequired.NoActionConfirmLogin
    elif (method != TwoFactorMethod.Unknown):
        return UserActionRequired.TwoFactorRequired
    else: #if TwoFactorMethod.InvalidAuthData or an invalid number
        return UserActionRequired.InvalidAuthData

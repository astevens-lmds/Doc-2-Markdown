"""Independently inspect mode bits on POSIX and the actual DACL on NTFS."""
import os
import stat


def private_mode(path):
    if os.name != "nt":
        return stat.S_IMODE(path.lstat().st_mode)
    import win32api
    import win32con
    import win32security as security
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    user = security.GetTokenInformation(token, security.TokenUser)[0]
    sd = security.GetFileSecurity(str(path), security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
    assert sd.GetSecurityDescriptorOwner() == user
    acl = sd.GetSecurityDescriptorDacl()
    assert acl is not None and acl.GetAceCount() == 1
    (kind, flags), mask, sid = acl.GetAce(0)
    assert kind == 0 and sid == user and mask == 0x1F01FF
    if path.is_dir():
        assert flags & 3 == 3  # object and container inheritance
        return 0o700
    return 0o600

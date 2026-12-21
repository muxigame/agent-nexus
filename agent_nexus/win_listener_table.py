"""Windows listener-only port/owner snapshots. Native waits do not hold the GIL."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import socket
from ctypes import wintypes

_OWNER_PID_LISTENER=3
_LISTEN=2
_INSUFFICIENT_BUFFER=122
_SIZE_CAP=16*1024*1024


class TableUnavailable(RuntimeError):
    """An absent, ambiguous or invalid table must never be interpreted as an idle port."""


class _Row4(ctypes.Structure):
    _fields_=[("state",wintypes.DWORD),("local",wintypes.DWORD),("port",wintypes.DWORD),
              ("remote",wintypes.DWORD),("remote_port",wintypes.DWORD),("pid",wintypes.DWORD)]


class _Row6(ctypes.Structure):
    _fields_=[("local",ctypes.c_ubyte*16),("scope",wintypes.DWORD),("port",wintypes.DWORD),
              ("remote",ctypes.c_ubyte*16),("remote_scope",wintypes.DWORD),
              ("remote_port",wintypes.DWORD),("state",wintypes.DWORD),("pid",wintypes.DWORD)]


@lru_cache(maxsize=1)
def _native_query():
    # WinDLL releases the GIL while inside the Win32 call, unlike PyDLL or a C wrapper holding it.
    iphelper=ctypes.WinDLL("iphlpapi",use_last_error=True)
    call=iphelper.GetExtendedTcpTable
    call.argtypes=(ctypes.c_void_p,ctypes.POINTER(wintypes.DWORD),wintypes.BOOL,
                   wintypes.ULONG,ctypes.c_int,wintypes.ULONG)
    call.restype=wintypes.DWORD
    return call


def _read_family(call, family, row_type, ports, owners):
    size=wintypes.DWORD(0)
    status=call(None,ctypes.byref(size),False,family,_OWNER_PID_LISTENER,0)
    if status not in (0,_INSUFFICIENT_BUFFER):
        raise TableUnavailable(f"IPv{4 if family==socket.AF_INET else 6} listener table error {status}")
    for _ in range(3):
        allocated=size.value
        if not 4<=allocated<=_SIZE_CAP:
            raise TableUnavailable("invalid TCP listener table size")
        buf=ctypes.create_string_buffer(allocated)
        status=call(buf,ctypes.byref(size),False,family,_OWNER_PID_LISTENER,0)
        if status==_INSUFFICIENT_BUFFER:
            continue
        if status!=0:
            raise TableUnavailable(f"IPv{4 if family==socket.AF_INET else 6} listener table error {status}")
        used=size.value
        row_size=ctypes.sizeof(row_type)
        if not 4<=used<=allocated:
            raise TableUnavailable("truncated TCP listener header")
        count=wintypes.DWORD.from_buffer(buf).value
        if count>(used-4)//row_size:
            raise TableUnavailable("truncated TCP listener rows")
        for index in range(count):
            row=row_type.from_buffer(buf,4+index*row_size)
            port=socket.ntohs(row.port&0xffff)
            if row.state!=_LISTEN or not port:
                raise TableUnavailable("unexpected row in TCP listener table")
            if ports is None or port in ports:
                owners.setdefault(port,set()).add(row.pid)
        return
    raise TableUnavailable("TCP listener table changed during three attempts")


def listener_owners(ports=None):
    """Read both tables successfully, or return no partial snapshot (raise)."""
    if (ctypes.sizeof(wintypes.DWORD),ctypes.sizeof(_Row4),ctypes.sizeof(_Row6))!=(4,24,56):
        raise TableUnavailable("unsupported TCP listener table layout")
    try:
        call=_native_query()
        owners={}
        _read_family(call,socket.AF_INET,_Row4,ports,owners)
        _read_family(call,socket.AF_INET6,_Row6,ports,owners)
        return owners
    except (AttributeError,OSError,OverflowError,ValueError,ctypes.ArgumentError) as exc:
        raise TableUnavailable("Windows TCP listener query unavailable") from exc


def ownership(owners,port):
    values=owners.get(port)
    if not values:
        return False,None
    if len(values)!=1 or 0 in values:
        raise TableUnavailable(f"port {port} is occupied but has no unique owner")
    return True,next(iter(values))

"""Bounded structural validation worker. This is NOT antivirus scanning."""
import io
import json
import logging
from pathlib import Path
import struct
import sys
import warnings
import zlib

MAX_BYTES = 10_000_000
MAX_PIXELS = 20_000_000
TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}


def restrict_worker():
    """Limit this parser process only; fail closed if OS limits cannot be installed."""
    if sys.platform != "win32":
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
        resource.setrlimit(resource.RLIMIT_CPU,(10,10))
        return None
    import ctypes
    from ctypes import wintypes
    class Basic(ctypes.Structure):
        _fields_ = [("process_time",ctypes.c_longlong),("job_time",ctypes.c_longlong),("flags",wintypes.DWORD),
            ("minimum",ctypes.c_size_t),("maximum",ctypes.c_size_t),("active",wintypes.DWORD),
            ("affinity",ctypes.c_size_t),("priority",wintypes.DWORD),("scheduling",wintypes.DWORD)]
    class Counters(ctypes.Structure):
        _fields_ = [(name,ctypes.c_ulonglong) for name in ("read_ops","write_ops","other_ops","read_bytes","write_bytes","other_bytes")]
    class Extended(ctypes.Structure):
        _fields_ = [("basic",Basic),("io",Counters),("process_memory",ctypes.c_size_t),
            ("job_memory",ctypes.c_size_t),("peak_process",ctypes.c_size_t),("peak_job",ctypes.c_size_t)]
    kernel = ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p,wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE,wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    handle = kernel.CreateJobObjectW(None,None)
    limits = Extended()
    limits.basic.flags = 0x100 | 0x2 | 0x2000  # Process memory, CPU time, kill on close.
    limits.basic.process_time = 10*10_000_000
    limits.process_memory = 512*1024*1024
    if not handle or not kernel.SetInformationJobObject(handle,9,ctypes.byref(limits),ctypes.sizeof(limits)) or not kernel.AssignProcessToJobObject(handle,kernel.GetCurrentProcess()):
        raise InvalidDocument()
    return handle


class InvalidDocument(ValueError):
    pass


def validate_content(data):
    """Decode supported formats; reject truncation, active PDF features and trailers."""
    if not data or len(data) > MAX_BYTES:
        raise InvalidDocument()
    if data.startswith(b"%PDF-"):
        from pypdf import PdfReader
        from pypdf.generic import DictionaryObject, ArrayObject, IndirectObject
        if not data.rstrip().endswith(b"%%EOF"):
            raise InvalidDocument()
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
            raise InvalidDocument()
        blocked = {"/JavaScript", "/JS", "/OpenAction", "/AA", "/Launch", "/EmbeddedFiles", "/EmbeddedFile",
                   "/Filespec", "/EF", "/RichMedia", "/XFA", "/AcroForm", "/SubmitForm", "/ImportData", "/GoToR",
                   "/URI", "/GoToE", "/Rendition", "/Movie", "/Sound", "/3D"}
        seen, count = set(), 0
        def walk(value, depth=0):
            nonlocal count
            count += 1
            if count > 20000 or depth > 80:
                raise InvalidDocument()
            if isinstance(value, IndirectObject):
                key = (value.idnum, value.generation)
                if key in seen: return
                seen.add(key)
                value = value.get_object()
            if isinstance(value, DictionaryObject):
                if any(str(key) in blocked for key in value) or str(value.get("/S", "")) in blocked or str(value.get("/Type", "")) in blocked:
                    raise InvalidDocument()
                for child in value.values(): walk(child, depth+1)
            elif isinstance(value, ArrayObject):
                for child in value: walk(child, depth+1)
        walk(reader.trailer)
        # Inspect all indexed objects, not only reachable catalog fields.
        for generation, entries in reader.xref.items():
            if generation == 65535: continue
            for number in entries:
                if number: walk(IndirectObject(number, generation, reader))
        for page in reader.pages:
            if page.mediabox.width <= 0 or page.mediabox.height <= 0:
                raise InvalidDocument()
            contents = page.get_contents()
            if contents is not None:
                # Force token parsing as well as stream decoding.
                if len(contents.get_data()) > 20_000_000 or len(contents.operations) > 100000:
                    raise InvalidDocument()
        return "application/pdf"
    from PIL import Image
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        position, ended = 8, False
        while position < len(data):
            if position + 12 > len(data): raise InvalidDocument()
            length = struct.unpack(">I", data[position:position+4])[0]
            name = data[position+4:position+8]
            end = position + 12 + length
            if end > len(data) or zlib.crc32(data[position+4:end-4]) & 0xffffffff != struct.unpack(">I",data[end-4:end])[0]:
                raise InvalidDocument()
            if name == b"acTL": raise InvalidDocument()
            position = end
            if name == b"IEND":
                ended = length == 0 and position == len(data)
                break
        if not ended: raise InvalidDocument()
        expected = "PNG"
    elif data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
        position, entropy, ended = 2, False, False
        while position < len(data):
            if entropy:
                marker_at = data.find(b"\xff",position)
                if marker_at < 0: raise InvalidDocument()
                position = marker_at
            if data[position] != 255: raise InvalidDocument()
            while position < len(data) and data[position] == 255: position += 1
            if position >= len(data): raise InvalidDocument()
            marker = data[position]
            position += 1
            if entropy and (marker == 0 or 0xd0 <= marker <= 0xd7): continue
            entropy = False
            if marker == 0xd9:
                ended = position == len(data)
                break
            if marker in (0,0xd8) or position+2 > len(data): raise InvalidDocument()
            length = struct.unpack(">H",data[position:position+2])[0]
            if length < 2 or position+length > len(data): raise InvalidDocument()
            position += length
            entropy = marker == 0xda
        if not ended: raise InvalidDocument()
        expected = "JPEG"
    else:
        raise InvalidDocument()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with Image.open(io.BytesIO(data), formats=[expected]) as image:
            if image.width * image.height > MAX_PIXELS or getattr(image,"n_frames",1) != 1:
                raise InvalidDocument()
            image.verify()
        with Image.open(io.BytesIO(data), formats=[expected]) as image:
            image.load()
    return "image/png" if expected == "PNG" else "image/jpeg"


def validate_upload(data, filename):
    """Run parser outside the web worker with a deadline and sanitized output only."""
    import subprocess
    suffix = Path(filename or "").suffix.lower()
    if suffix not in TYPES or not data or len(data) > MAX_BYTES:
        raise InvalidDocument()
    try:
        result = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve())], input=data,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False)
        detected = json.loads(result.stdout) if result.returncode == 0 else None
        if detected != TYPES[suffix]: raise InvalidDocument()
        return detected
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise InvalidDocument() from None


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        worker_limit_handle = restrict_worker()
        value = validate_content(sys.stdin.buffer.read(MAX_BYTES+1))
        sys.stdout.write(json.dumps(value))
    except Exception:
        sys.exit(1)

#!/usr/bin/env python
from __future__ import annotations

import logging
import re
import shlex
import string
import subprocess
import sys
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from csv import QUOTE_NONE
from errno import ENOENT
from functools import wraps
from glob import iglob
from io import BytesIO
from os import environ
from os import extsep
from os import linesep
from os import remove
from os.path import normcase
from os.path import normpath
from os.path import realpath
from tempfile import NamedTemporaryFile
from time import sleep
from typing import Any
from typing import cast
from typing import Literal
from typing import overload
from typing import TYPE_CHECKING
from typing import TypeVar
from typing import Union

from packaging.version import InvalidVersion
from packaging.version import parse
from packaging.version import Version
from PIL import Image


tesseract_cmd: str = 'tesseract'

try:
    from numpy import ndarray

    numpy_installed = True
except ModuleNotFoundError:
    numpy_installed = False

try:
    import pandas as pd

    pandas_installed = True
except ModuleNotFoundError:
    pandas_installed = False

if TYPE_CHECKING:
    from numpy import ndarray as _NDArray
    from pandas import DataFrame as _DataFrame

    ImageInput = Union[Image.Image, str, _NDArray[Any, Any]]
    PrepareImageInput = Union[Image.Image, _NDArray[Any, Any]]
    DataFrame = _DataFrame
else:
    ImageInput = Any
    PrepareImageInput = Any
    DataFrame = Any

_T = TypeVar('_T')

LOGGER = logging.getLogger('pytesseract')

DEFAULT_ENCODING = 'utf-8'
LANG_PATTERN = re.compile('^[a-z0-9_]+$')
RGB_MODE = 'RGB'
SUPPORTED_FORMATS = {
    'JPEG',
    'JPEG2000',
    'PNG',
    'PBM',
    'PGM',
    'PPM',
    'TIFF',
    'BMP',
    'GIF',
    'WEBP',
}

OSD_KEYS = {
    'Page number': ('page_num', int),
    'Orientation in degrees': ('orientation', int),
    'Rotate': ('rotate', int),
    'Orientation confidence': ('orientation_conf', float),
    'Script': ('script', str),
    'Script confidence': ('script_conf', float),
}

EXTENTION_TO_CONFIG = {
    'box': 'tessedit_create_boxfile=1 batch.nochop makebox',
    'xml': 'tessedit_create_alto=1',
    'hocr': 'tessedit_create_hocr=1',
    'tsv': 'tessedit_create_tsv=1',
}

TESSERACT_MIN_VERSION = Version('3.05')
TESSERACT_ALTO_VERSION = Version('4.1.0')


class Output:
    BYTES: Literal['bytes'] = 'bytes'
    DATAFRAME: Literal['data.frame'] = 'data.frame'
    DICT: Literal['dict'] = 'dict'
    STRING: Literal['string'] = 'string'


class PandasNotSupported(EnvironmentError):
    def __init__(self) -> None:
        super().__init__('Missing pandas package')


class TesseractError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message
        self.args = (status, message)


class TesseractNotFoundError(EnvironmentError):
    def __init__(self) -> None:
        super().__init__(
            f"{tesseract_cmd} is not installed or it's not in your PATH."
            f' See README file for more information.',
        )


class TSVNotSupported(EnvironmentError):
    def __init__(self) -> None:
        super().__init__(
            'TSV output not supported. Tesseract >= 3.05 required',
        )


class ALTONotSupported(EnvironmentError):
    def __init__(self) -> None:
        super().__init__(
            'ALTO output not supported. Tesseract >= 4.1.0 required',
        )


def kill(process: subprocess.Popen[bytes], code: int) -> None:
    process.terminate()
    try:
        process.wait(1)
    except TypeError:  # python2 Popen.wait(1) fallback
        sleep(1)
    except Exception:  # python3 subprocess.TimeoutExpired
        pass
    finally:
        process.kill()
        process.returncode = code


@contextmanager
def timeout_manager(
    proc: subprocess.Popen[bytes],
    seconds: float | None = None,
) -> Iterator[bytes]:
    try:
        if not seconds:
            yield proc.communicate()[1]
            return

        try:
            _, error_string = proc.communicate(timeout=seconds)
            yield error_string
        except subprocess.TimeoutExpired:
            kill(proc, -1)
            raise RuntimeError('Tesseract process timeout')
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def run_once(func: Callable[..., _T]) -> Callable[..., _T]:
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> _T:
        if not kwargs.pop('cached', False) or wrapper_state._result is wrapper:
            wrapper_state._result = func(*args, **kwargs)
        return cast(_T, wrapper_state._result)

    wrapper_state: Any = wrapper
    wrapper_state._result = wrapper
    return wrapper


def get_errors(error_string: bytes) -> str:
    return ' '.join(
        line for line in error_string.decode(DEFAULT_ENCODING).splitlines()
    ).strip()


def cleanup(temp_name: str) -> None:
    """Tries to remove temp files by filename wildcard path."""
    for filename in iglob(f'{temp_name}*' if temp_name else temp_name):
        try:
            remove(filename)
        except OSError as e:
            if e.errno != ENOENT:
                raise


def prepare(image: PrepareImageInput) -> tuple[Image.Image, str]:
    if numpy_installed and isinstance(image, ndarray):
        image = Image.fromarray(image)

    if not isinstance(image, Image.Image):
        raise TypeError('Unsupported image object')

    extension = 'PNG' if not image.format else image.format
    if extension not in SUPPORTED_FORMATS:
        raise TypeError('Unsupported image format/type')

    if 'A' in image.getbands():
        # discard and replace the alpha channel with white background
        background = Image.new(RGB_MODE, image.size, (255, 255, 255))
        background.paste(image, (0, 0), image.getchannel('A'))
        image = background

    image.format = extension
    return image, extension


@contextmanager
def save(image: ImageInput) -> Iterator[tuple[str, str]]:
    try:
        with NamedTemporaryFile(prefix='tess_', delete=False) as f:
            if isinstance(image, str):
                yield f.name, realpath(normpath(normcase(image)))
                return
            image, extension = prepare(image)
            input_file_name = f'{f.name}_input{extsep}{extension}'
            image.save(input_file_name, format=image.format)
            yield f.name, input_file_name
    finally:
        cleanup(f.name)


def subprocess_args(include_stdout: bool = True) -> dict[str, Any]:
    # See https://github.com/pyinstaller/pyinstaller/wiki/Recipe-subprocess
    # for reference and comments.

    kwargs: dict[str, Any] = {
        'stdin': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'startupinfo': None,
        'env': environ,
    }

    if hasattr(subprocess, 'STARTUPINFO'):
        kwargs['startupinfo'] = subprocess.STARTUPINFO()
        kwargs['startupinfo'].dwFlags |= subprocess.STARTF_USESHOWWINDOW
        kwargs['startupinfo'].wShowWindow = subprocess.SW_HIDE

    if include_stdout:
        kwargs['stdout'] = subprocess.PIPE
    else:
        kwargs['stdout'] = subprocess.DEVNULL

    return kwargs


def run_tesseract(
    input_filename: str,
    output_filename_base: str,
    extension: str,
    lang: str | None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
) -> None:
    cmd_args: list[str] = []
    not_windows = not (sys.platform == 'win32')

    if not_windows and nice != 0:
        cmd_args += ('nice', '-n', str(nice))

    cmd_args += (tesseract_cmd, input_filename, output_filename_base)

    if lang is not None:
        cmd_args += ('-l', lang)

    if config:
        cmd_args += shlex.split(config, posix=not_windows)

    for _extension in extension.split():
        if _extension not in {'box', 'osd', 'tsv', 'xml'}:
            cmd_args.append(_extension)
    LOGGER.debug('%r', cmd_args)

    try:
        proc = subprocess.Popen(cmd_args, **subprocess_args())
    except OSError as e:
        if e.errno != ENOENT:
            raise
        else:
            raise TesseractNotFoundError()

    with timeout_manager(proc, timeout) as error_string:
        if proc.returncode:
            raise TesseractError(proc.returncode, get_errors(error_string))


@overload
def _read_output(
    filename: str,
    return_bytes: Literal[False] = False,
) -> str: ...


@overload
def _read_output(filename: str, return_bytes: Literal[True]) -> bytes: ...


@overload
def _read_output(
    filename: str,
    return_bytes: bool = False,
) -> str | bytes: ...


def _read_output(filename: str, return_bytes: bool = False) -> str | bytes:
    with open(filename, 'rb') as output_file:
        if return_bytes:
            return output_file.read()
        return output_file.read().decode(DEFAULT_ENCODING)


@overload
def run_and_get_multiple_output(
    image: ImageInput,
    extensions: list[str],
    lang: str | None = None,
    nice: int = 0,
    timeout: float = 0,
    return_bytes: Literal[False] = False,
) -> list[str | bytes]: ...


@overload
def run_and_get_multiple_output(
    image: ImageInput,
    extensions: list[str],
    lang: str | None,
    nice: int,
    timeout: float,
    return_bytes: Literal[True],
) -> list[bytes]: ...


@overload
def run_and_get_multiple_output(
    image: ImageInput,
    extensions: list[str],
    lang: str | None = None,
    nice: int = 0,
    timeout: float = 0,
    *,
    return_bytes: Literal[True],
) -> list[bytes]: ...


@overload
def run_and_get_multiple_output(
    image: ImageInput,
    extensions: list[str],
    lang: str | None = None,
    nice: int = 0,
    timeout: float = 0,
    return_bytes: bool = False,
) -> list[str | bytes] | list[bytes]: ...


def run_and_get_multiple_output(
    image: ImageInput,
    extensions: list[str],
    lang: str | None = None,
    nice: int = 0,
    timeout: float = 0,
    return_bytes: bool = False,
) -> list[str | bytes] | list[bytes]:
    config = ' '.join(
        EXTENTION_TO_CONFIG.get(extension, '') for extension in extensions
    ).strip()
    if config:
        config = f'-c {config}'
    else:
        config = ''

    with save(image) as (temp_name, input_filename):
        kwargs: dict[str, Any] = {
            'input_filename': input_filename,
            'output_filename_base': temp_name,
            'extension': ' '.join(extensions),
            'lang': lang,
            'config': config,
            'nice': nice,
            'timeout': timeout,
        }

        run_tesseract(**kwargs)

        return [
            _read_output(
                f"{kwargs['output_filename_base']}{extsep}{extension}",
                True if extension in {'pdf', 'hocr'} else return_bytes,
            )
            for extension in extensions
        ]


@overload
def run_and_get_output(
    image: ImageInput,
    extension: str = '',
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
    return_bytes: Literal[False] = False,
) -> str: ...


@overload
def run_and_get_output(
    image: ImageInput,
    extension: str,
    lang: str | None,
    config: str,
    nice: int,
    timeout: float,
    return_bytes: Literal[True],
) -> bytes: ...


@overload
def run_and_get_output(
    image: ImageInput,
    extension: str = '',
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
    *,
    return_bytes: Literal[True],
) -> bytes: ...


@overload
def run_and_get_output(
    image: ImageInput,
    extension: str = '',
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
    return_bytes: bool = False,
) -> str | bytes: ...


def run_and_get_output(
    image: ImageInput,
    extension: str = '',
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
    return_bytes: bool = False,
) -> str | bytes:
    with save(image) as (temp_name, input_filename):
        kwargs: dict[str, Any] = {
            'input_filename': input_filename,
            'output_filename_base': temp_name,
            'extension': extension,
            'lang': lang,
            'config': config,
            'nice': nice,
            'timeout': timeout,
        }

        run_tesseract(**kwargs)
        return _read_output(
            f"{kwargs['output_filename_base']}{extsep}{extension}",
            return_bytes,
        )


def file_to_dict(
    tsv: str,
    cell_delimiter: str,
    str_col_idx: int,
) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}
    rows = [row.split(cell_delimiter) for row in tsv.strip().split('\n')]
    if len(rows) < 2:
        return result

    header = rows.pop(0)
    length = len(header)
    if len(rows[-1]) < length:
        # Fixes bug that occurs when last text string in TSV is null, and
        # last row is missing a final cell in TSV file
        rows[-1].append('')

    if str_col_idx < 0:
        str_col_idx += length

    for i, head in enumerate(header):
        result[head] = list()
        for row in rows:
            if len(row) <= i:
                continue

            val: int | str
            if i != str_col_idx:
                try:
                    val = int(float(row[i]))
                except ValueError:
                    val = row[i]
            else:
                val = row[i]

            result[head].append(val)

    return result


def is_valid(val: str, _type: type[Any]) -> bool:
    if _type is int:
        return val.isdigit()

    if _type is float:
        try:
            float(val)
            return True
        except ValueError:
            return False

    return True


def osd_to_dict(osd: str) -> dict[str, Any]:
    return {
        OSD_KEYS[kv[0]][0]: OSD_KEYS[kv[0]][1](kv[1])
        for kv in (line.split(': ') for line in osd.split('\n'))
        if len(kv) == 2 and is_valid(kv[1], OSD_KEYS[kv[0]][1])
    }


@run_once
def get_languages(config: str = '') -> list[str]:
    cmd_args = [tesseract_cmd, '--list-langs']
    if config:
        cmd_args += shlex.split(config)

    try:
        result = subprocess.run(
            cmd_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError:
        raise TesseractNotFoundError()

    if result.returncode < 0:
        # Killed by a signal. Tesseract 5.5.0 aborts (SIGABRT) instead of
        # exiting with status 1 when --tessdata-dir is not a readable
        # directory. Treat it like a failed listing: no languages.
        LOGGER.warning(
            '%r was terminated by signal %d',
            cmd_args,
            -result.returncode,
        )
    elif result.returncode not in (0, 1):
        # tesseract 3.x
        raise TesseractNotFoundError()

    languages: list[str] = []
    if result.stdout:
        for line in result.stdout.decode(DEFAULT_ENCODING).split(linesep):
            lang = line.strip()
            if LANG_PATTERN.match(lang):
                languages.append(lang)

    return languages


@run_once
def get_tesseract_version() -> Version:
    """
    Returns Version object of the Tesseract version
    """
    try:
        output = subprocess.check_output(
            [tesseract_cmd, '--version'],
            stderr=subprocess.STDOUT,
            env=environ,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        raise TesseractNotFoundError()

    raw_version = output.decode(DEFAULT_ENCODING)
    str_version, *_ = raw_version.lstrip(string.printable[10:]).partition(' ')
    str_version, *_ = str_version.partition('-')

    try:
        version = parse(str_version)
        assert version >= TESSERACT_MIN_VERSION
    except (AssertionError, InvalidVersion):
        raise SystemExit(f'Invalid tesseract version: "{raw_version}"')

    return version


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: Literal['string'] = Output.STRING,
    timeout: float = 0,
) -> str: ...


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, str]: ...


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, str]: ...


@overload
def image_to_string(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, str] | str: ...


def image_to_string(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, str] | str:
    """
    Returns the result of a Tesseract OCR run on the provided image to string
    """
    args = (image, 'txt', lang, config, nice, timeout)

    outputs: dict[str, Callable[[], bytes | dict[str, str] | str]] = {
        Output.BYTES: lambda: run_and_get_output(*args, True),
        Output.DICT: lambda: {'text': run_and_get_output(*args)},
        Output.STRING: lambda: run_and_get_output(*args),
    }
    return outputs[output_type]()


def image_to_pdf_or_hocr(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    extension: str = 'pdf',
    timeout: float = 0,
) -> bytes:
    """
    Returns the result of a Tesseract OCR run on the provided image to pdf/hocr
    """

    if extension not in {'pdf', 'hocr'}:
        raise ValueError(f'Unsupported extension: {extension}')

    if extension == 'hocr':
        config = f'-c tessedit_create_hocr=1 {config.strip()}'

    args = (image, extension, lang, config, nice, timeout)

    return run_and_get_output(*args, True)


def image_to_alto_xml(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    timeout: float = 0,
) -> bytes:
    """
    Returns the result of a Tesseract OCR run on the provided image to ALTO XML
    """

    if get_tesseract_version(cached=True) < TESSERACT_ALTO_VERSION:
        raise ALTONotSupported()

    config = f'-c tessedit_create_alto=1 {config.strip()}'
    args = (image, 'xml', lang, config, nice, timeout)

    return run_and_get_output(*args, True)


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: Literal['string'] = Output.STRING,
    timeout: float = 0,
) -> str: ...


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, list[Any]]: ...


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, list[Any]]: ...


@overload
def image_to_boxes(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, list[Any]] | str: ...


def image_to_boxes(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, list[Any]] | str:
    """
    Returns string containing recognized characters and their box boundaries
    """
    config = (
        f'{config.strip()} -c tessedit_create_boxfile=1 batch.nochop makebox'
    )
    args = (image, 'box', lang, config, nice, timeout)

    outputs: dict[str, Callable[[], bytes | dict[str, list[Any]] | str]] = {
        Output.BYTES: lambda: run_and_get_output(*args, True),
        Output.DICT: lambda: file_to_dict(
            f'char left bottom right top page\n{run_and_get_output(*args)}',
            ' ',
            0,
        ),
        Output.STRING: lambda: run_and_get_output(*args),
    }
    return outputs[output_type]()


def get_pandas_output(
    args: Sequence[Any],
    config: Mapping[str, Any] | None = None,
) -> DataFrame:
    if not pandas_installed:
        raise PandasNotSupported()

    kwargs: dict[str, Any] = {'quoting': QUOTE_NONE, 'sep': '\t'}
    try:
        if config is not None:
            kwargs.update(config)
    except (TypeError, ValueError):
        pass

    return cast(
        DataFrame,
        pd.read_csv(BytesIO(cast(bytes, run_and_get_output(*args))), **kwargs),
    )


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: Literal['string'] = Output.STRING,
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> str: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['bytes'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> bytes: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['bytes'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> bytes: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['dict'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> dict[str, list[Any]]: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['dict'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> dict[str, list[Any]]: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['data.frame'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> DataFrame: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['data.frame'],
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> DataFrame: ...


@overload
def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> bytes | dict[str, list[Any]] | DataFrame | str: ...


def image_to_data(
    image: ImageInput,
    lang: str | None = None,
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
    pandas_config: Mapping[str, Any] | None = None,
) -> bytes | dict[str, list[Any]] | DataFrame | str:
    """
    Returns string containing box boundaries, confidences,
    and other information. Requires Tesseract 3.05+
    """

    if get_tesseract_version(cached=True) < TESSERACT_MIN_VERSION:
        raise TSVNotSupported()

    config = f'-c tessedit_create_tsv=1 {config.strip()}'
    args = (image, 'tsv', lang, config, nice, timeout)

    outputs: dict[
        str,
        Callable[[], bytes | dict[str, list[Any]] | DataFrame | str],
    ] = {
        Output.BYTES: lambda: run_and_get_output(*args, True),
        Output.DATAFRAME: lambda: get_pandas_output(
            [*args, True],
            pandas_config,
        ),
        Output.DICT: lambda: file_to_dict(run_and_get_output(*args), '\t', -1),
        Output.STRING: lambda: run_and_get_output(*args),
    }
    return outputs[output_type]()


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None = 'osd',
    config: str = '',
    nice: int = 0,
    output_type: Literal['string'] = Output.STRING,
    timeout: float = 0,
) -> str: ...


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None = 'osd',
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['bytes'],
    timeout: float = 0,
) -> bytes: ...


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None,
    config: str,
    nice: int,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, Any]: ...


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None = 'osd',
    config: str = '',
    nice: int = 0,
    *,
    output_type: Literal['dict'],
    timeout: float = 0,
) -> dict[str, Any]: ...


@overload
def image_to_osd(
    image: ImageInput,
    lang: str | None = 'osd',
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, Any] | str: ...


def image_to_osd(
    image: ImageInput,
    lang: str | None = 'osd',
    config: str = '',
    nice: int = 0,
    output_type: str = Output.STRING,
    timeout: float = 0,
) -> bytes | dict[str, Any] | str:
    """
    Returns string containing the orientation and script detection (OSD)
    """
    config = f'--psm 0 {config.strip()}'
    args = (image, 'osd', lang, config, nice, timeout)

    outputs: dict[str, Callable[[], bytes | dict[str, Any] | str]] = {
        Output.BYTES: lambda: run_and_get_output(*args, True),
        Output.DICT: lambda: osd_to_dict(run_and_get_output(*args)),
        Output.STRING: lambda: run_and_get_output(*args),
    }
    return outputs[output_type]()


def main() -> int | None:
    if len(sys.argv) == 2:
        filename, lang = sys.argv[1], None
    elif len(sys.argv) == 4 and sys.argv[1] == '-l':
        filename, lang = sys.argv[3], sys.argv[2]
    else:
        print('Usage: pytesseract [-l lang] input_file\n', file=sys.stderr)
        return 2

    try:
        with Image.open(filename) as img:
            print(image_to_string(img, lang=lang))
    except TesseractNotFoundError as e:
        print(f'{str(e)}\n', file=sys.stderr)
        return 1
    except OSError as e:
        print(f'{type(e).__name__}: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

from __future__ import annotations

import configparser
import inspect
import os
import sys
import typing
from unittest import mock

from packaging.version import Version

import pytesseract
from pytesseract import pytesseract as pt


PUBLIC_FUNCTIONS = [
    pt._read_output,
    pt.cleanup,
    pt.file_to_dict,
    pt.get_errors,
    pt.get_languages,
    pt.get_pandas_output,
    pt.get_tesseract_version,
    pt.image_to_alto_xml,
    pt.image_to_boxes,
    pt.image_to_data,
    pt.image_to_osd,
    pt.image_to_pdf_or_hocr,
    pt.image_to_string,
    pt.is_valid,
    pt.kill,
    pt.main,
    pt.osd_to_dict,
    pt.prepare,
    pt.run_and_get_multiple_output,
    pt.run_and_get_output,
    pt.run_once,
    pt.run_tesseract,
    pt.save,
    pt.subprocess_args,
    pt.timeout_manager,
]


def test_py_typed_marker_exists():
    package_dir = os.path.dirname(pytesseract.__file__)
    py_typed_path = os.path.join(package_dir, 'py.typed')
    assert os.path.isfile(py_typed_path)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    setup_cfg_path = os.path.join(repo_root, 'setup.cfg')
    if os.path.isfile(setup_cfg_path):
        parser = configparser.ConfigParser()
        parser.read(setup_cfg_path)
        assert parser.has_option('options.package_data', 'pytesseract')
        assert 'py.typed' in parser.get('options.package_data', 'pytesseract')


def test_package_all_exports():
    assert hasattr(pytesseract, '__all__')
    expected = {
        'ALTONotSupported',
        'Output',
        'TSVNotSupported',
        'TesseractError',
        'TesseractNotFoundError',
        '__version__',
        'get_languages',
        'get_tesseract_version',
        'image_to_alto_xml',
        'image_to_boxes',
        'image_to_data',
        'image_to_osd',
        'image_to_pdf_or_hocr',
        'image_to_string',
        'pytesseract',
        'run_and_get_multiple_output',
        'run_and_get_output',
    }
    assert set(pytesseract.__all__) == expected
    for name in pytesseract.__all__:
        assert hasattr(pytesseract, name)


def test_output_annotations():
    hints = typing.get_type_hints(pt.Output)
    assert set(hints) == {'BYTES', 'DATAFRAME', 'DICT', 'STRING'}
    assert 'tesseract_cmd' in pt.__annotations__


def test_functions_have_complete_type_hints():
    for func in PUBLIC_FUNCTIONS:
        for candidate in (func, getattr(func, '__wrapped__', func)):
            sig = inspect.signature(candidate)
            annotations = candidate.__annotations__
            assert 'return' in annotations, (
                f'{candidate.__name__} missing return hint'
            )
            for param_name in sig.parameters:
                assert param_name in annotations, (
                    f'{candidate.__name__} missing hint for {param_name}'
                )
            if sys.version_info >= (3, 10):
                hints = typing.get_type_hints(candidate)
                assert 'return' in hints
                for param_name in sig.parameters:
                    assert param_name in hints


def test_overloads_registered():
    if not hasattr(typing, 'get_overloads'):
        return

    expected_counts = [
        (pt._read_output, 3, 'return_bytes', 'str'),
        (
            pt.run_and_get_multiple_output,
            4,
            'return_bytes',
            'list[str | bytes]',
        ),
        (pt.run_and_get_output, 4, 'return_bytes', 'str'),
        (pt.image_to_string, 6, 'output_type', 'str'),
        (pt.image_to_boxes, 6, 'output_type', 'str'),
        (pt.image_to_data, 8, 'output_type', 'str'),
        (pt.image_to_osd, 6, 'output_type', 'str'),
    ]
    for func, count, discriminator, default_return in expected_counts:
        overloads = typing.get_overloads(func)
        assert len(overloads) == count
        first_sig = inspect.signature(overloads[0])
        assert (
            first_sig.parameters[discriminator].default
            is not inspect.Parameter.empty
        )
        assert overloads[0].__annotations__['return'] == default_return
        for middle in overloads[1:-1]:
            middle_sig = inspect.signature(middle)
            assert (
                middle_sig.parameters[discriminator].default
                is inspect.Parameter.empty
            )
        last_sig = inspect.signature(overloads[-1])
        assert (
            last_sig.parameters[discriminator].default
            is not inspect.Parameter.empty
        )


def test_run_once_caching_and_result_attribute():
    calls = 0

    @pt.run_once
    def compute(value: int) -> int:
        nonlocal calls
        calls += 1
        return value + calls

    first = compute(10)
    assert first == 11
    assert compute._result == 11
    assert compute(10, cached=True) == 11
    assert calls == 1
    second = compute(10)
    assert second == 12
    assert compute._result == 12
    assert calls == 2


def test_timeout_manager_allows_none_streams():
    proc = mock.Mock()
    proc.communicate.return_value = (b'', b'')
    proc.stdin = mock.Mock()
    proc.stdout = None
    proc.stderr = mock.Mock()

    with pt.timeout_manager(proc) as err:
        assert err == b''

    proc.stdin.close.assert_called_once_with()
    proc.stderr.close.assert_called_once_with()


def test_typed_dispatch_calls_run_and_get_output():
    with mock.patch.object(pt, 'run_and_get_output') as run_mock:
        run_mock.return_value = 'hello'
        assert pt.image_to_string('img.png') == 'hello'
        run_mock.assert_called_with('img.png', 'txt', None, '', 0, 0)

        assert pt.image_to_string('img.png', output_type=pt.Output.DICT) == {
            'text': 'hello',
        }

        run_mock.return_value = b'hello'
        assert (
            pt.image_to_string('img.png', output_type=pt.Output.BYTES)
            == b'hello'
        )
        run_mock.assert_called_with('img.png', 'txt', None, '', 0, 0, True)

        assert pt.image_to_pdf_or_hocr('img.png') == b'hello'
        run_mock.assert_called_with('img.png', 'pdf', None, '', 0, 0, True)

        with mock.patch.object(
            pt,
            'get_tesseract_version',
            return_value=Version('5.0.0'),
        ):
            assert pt.image_to_alto_xml('img.png') == b'hello'
            run_mock.assert_called_with(
                'img.png',
                'xml',
                None,
                '-c tessedit_create_alto=1 ',
                0,
                0,
                True,
            )

            run_mock.return_value = 'level\ttext\n1\thello\n'
            assert pt.image_to_data('img.png', output_type=pt.Output.DICT) == {
                'level': [1],
                'text': ['hello'],
            }

        run_mock.return_value = 'T 0 0 10 10 0\n'
        assert pt.image_to_boxes('img.png', output_type=pt.Output.DICT) == {
            'char': ['T'],
            'left': [0],
            'bottom': [0],
            'right': [10],
            'top': [10],
            'page': [0],
        }

        run_mock.return_value = 'Page number: 0\nOrientation in degrees: 90\n'
        assert pt.image_to_osd('img.png', output_type=pt.Output.DICT) == {
            'page_num': 0,
            'orientation': 90,
        }

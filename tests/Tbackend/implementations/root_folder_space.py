from collections import namedtuple
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.base.definitions import StatusType
from backend.implementations import root_folders


class RootFolderSpaceTest(TestCase):
    def test_warnings_use_available_bytes_and_clear_after_recovery(self):
        gib = 1024 ** 3
        root = '/fixture/comics/'
        usage = namedtuple('Usage', ('total', 'used', 'free'))
        almost = StatusType.ROOT_FOLDER_ALMOST_FULL
        full = StatusType.ROOT_FOLDER_FULL
        for total, available, expected in (
            (150 * 1024 * gib, 14 * 1024 * gib, None),
            (100 * gib, 10 * gib, None),
            (100 * gib, 9 * gib, almost),
            (100 * gib, gib, almost),
            (100 * gib, gib - 1, full),
            (0, 0, full),
        ):
            with self.subTest(total=total, available=available), \
                    patch.object(root_folders, 'isdir', return_value=True), \
                    patch.object(root_folders, 'disk_usage', return_value=usage(total, total - available, available)), \
                    patch.object(root_folders, 'StatusHandlers', return_value=Mock()) as statuses, \
                    patch.object(root_folders.RootFolders, '_RootFolders__get_folder_mapping', return_value={1: root}):
                root_folders.RootFolders().get_all()
                handler = statuses.return_value
                if expected is None:
                    handler.report.assert_not_called()
                else:
                    handler.report.assert_called_once_with(expected, root)
                self.assertCountEqual([entry.args for entry in handler.clear.call_args_list],
                                      [(status, root) for status in (almost, full) if status != expected])

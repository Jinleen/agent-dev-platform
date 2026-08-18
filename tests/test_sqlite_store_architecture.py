import unittest

from agent_dev_platform.control_plane._sqlite_admin import SQLiteAdminMixin
from agent_dev_platform.control_plane._sqlite_idempotency import SQLiteIdempotencyMixin
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore


class SQLiteStoreArchitectureTests(unittest.TestCase):
    def test_public_store_is_a_facade_over_bounded_internal_components(self) -> None:
        self.assertTrue(issubclass(SQLiteControlPlaneStore, SQLiteAdminMixin))
        self.assertTrue(issubclass(SQLiteControlPlaneStore, SQLiteIdempotencyMixin))
        self.assertIs(
            SQLiteControlPlaneStore.backup_to,
            SQLiteAdminMixin.backup_to,
        )
        self.assertIs(
            SQLiteControlPlaneStore.execute_staged_idempotent_value,
            SQLiteIdempotencyMixin.execute_staged_idempotent_value,
        )


if __name__ == "__main__":
    unittest.main()

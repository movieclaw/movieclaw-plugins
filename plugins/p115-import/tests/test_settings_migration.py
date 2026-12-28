"""工作台配置迁移、退役字段隔离、加密存储和失败回滚测试；不访问真实账号。"""
import asyncio
import copy
import unittest
from types import SimpleNamespace

from movieclaw_sdk.config_schema import describe_config
import p115_import as p


class Store:
    def __init__(self):
        self.data = {}
        self.writes = []
        self.fail = False

    async def get(self, key, default=None):
        return copy.deepcopy(self.data.get(key, default))

    async def set(self, key, value, secret=False):
        if self.fail:
            raise RuntimeError("模拟保存失败")
        self.data[key] = copy.deepcopy(value)
        self.writes.append((key, secret))


class Migration(unittest.IsolatedAsyncioTestCase):
    def legacy(self):
        return {"app_id": "123456", "login_app": "鸿蒙端", "offline_enabled": True,
                "offline_retry": False, "wecom_entry": True, "wecom_user": "test-user",
                "wecom_push_url": "https://fake.example/push/only-for-test", "dry_run": False}

    def active(self):
        values = {key: value for key, value in self.legacy().items() if not key.startswith("wecom_")}
        values["auto_cleanup_old"] = False
        values["api_speed"] = "balanced"
        return values

    def assert_no_retired_fields(self, cfg):
        view = cfg.view()
        self.assertEqual(set(view["values"]), set(self.active()))
        self.assertEqual(set(view["schema"]["properties"]), set(self.active()))
        self.assertEqual(view["secrets_set"], [])
        self.assertNotIn("wecom", repr(view))
        self.assertNotIn("企业微信", repr(view))
        self.assertNotIn("only-for-test", repr(view))
        self.assertEqual(set(type(cfg.current).model_fields), set(self.active()))

    async def test_plugin_has_no_host_settings_form(self):
        self.assertIsNone(p.apply.config)
        self.assertIsNone(describe_config(p.apply.config))

    async def test_first_migration_only_activates_supported_settings(self):
        store = Store()
        cfg = await p.SettingsManager.load(store, self.legacy())
        self.assertEqual(p.SettingsManager.serialize(cfg.current), self.active())
        self.assertEqual(store.writes, [(p.SettingsManager.KEY, True)])
        self.assert_no_retired_fields(cfg)
        await cfg.update({"app_id": "987"})
        again = await p.SettingsManager.load(store, self.legacy())
        self.assertEqual(again.current.app_id, "987")
        self.assert_no_retired_fields(again)
        self.assertTrue(all(secret for _, secret in store.writes))

    async def test_existing_retired_snapshot_is_inert_and_kept_encrypted_for_rollback(self):
        store = Store()
        await store.set(p.SettingsManager.KEY, self.legacy(), secret=True)
        cfg = await p.SettingsManager.load(store, {})
        self.assert_no_retired_fields(cfg)
        await cfg.update({"offline_retry": True})
        saved = await store.get(p.SettingsManager.KEY)
        for key, value in self.legacy().items():
            if key.startswith("wecom_"):
                self.assertEqual(saved[key], value)
        restarted = await p.SettingsManager.load(store, {})
        self.assertTrue(restarted.current.offline_retry)
        self.assert_no_retired_fields(restarted)
        self.assertTrue(all(secret for _, secret in store.writes))

    async def test_retired_settings_cannot_be_enabled_or_changed(self):
        cfg = await p.SettingsManager.load(Store(), self.legacy())
        for key, value in (("wecom_entry", True), ("wecom_user", "new-user"),
                           ("wecom_push_url", "https://fake.example/new")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                await cfg.update({key: value})
        self.assert_no_retired_fields(cfg)

    async def test_context_tracks_live_changes_and_validates(self):
        cfg = await p.SettingsManager.load(Store(), self.legacy())
        context = p.SettingsContext(SimpleNamespace(entry_id="p115-import"), cfg)
        self.assertEqual(context.entry_id, "p115-import")
        self.assertFalse(context.config.dry_run)
        await cfg.update({"dry_run": True})
        self.assertTrue(context.config.dry_run)
        for bad in ({"app_id": "1-not-digits"}, {"dry_run": "true"},
                    {"login_app": "not-a-client"}, {"unexpected": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await cfg.update(bad)
        self.assertEqual(cfg.current.app_id, "123456")
        self.assertTrue(cfg.current.dry_run)

    async def test_failed_save_preserves_in_memory_and_durable_state(self):
        store = Store()
        await store.set(p.SettingsManager.KEY, self.legacy(), secret=True)
        cfg = await p.SettingsManager.load(store, {})
        before = copy.deepcopy(store.data)
        store.fail = True
        with self.assertRaises(RuntimeError):
            await cfg.update({"app_id": "987"})
        self.assertEqual(store.data, before)
        self.assertEqual(cfg.current.app_id, "123456")
        self.assert_no_retired_fields(cfg)

    async def test_concurrent_partial_updates_do_not_clobber_each_other(self):
        store = Store()
        cfg = await p.SettingsManager.load(store, self.legacy())
        await asyncio.gather(cfg.update({"app_id": "123"}), cfg.update({"offline_retry": True}))
        self.assertEqual(cfg.current.app_id, "123")
        self.assertTrue(cfg.current.offline_retry)
        restarted = await p.SettingsManager.load(store, {})
        self.assertEqual(restarted.current.app_id, "123")
        self.assertTrue(restarted.current.offline_retry)


if __name__ == "__main__":
    unittest.main()

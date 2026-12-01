import unittest
from unittest.mock import Mock, patch
from fastapi import HTTPException
from app.variant_cleanup import plan_variant_cleanup, sync_variant_cleanup


class VariantCleanupTests(unittest.TestCase):
    def setUp(self):
        self.skus = [{"sku_id": "green"}]
        self.state = {1: {"ae_sku_id": "green", "label": "Green", "locks": {}, "price": "654.94"},
                      2: {"ae_sku_id": "orange", "label": "Orange", "locks": {}},
                      3: {"ae_sku_id": "pink", "label": "Pink", "locks": {"price": True}}}

    def test_preview_only_removes_unmatched_unlocked_skus(self):
        plan = plan_variant_cleanup(self.skus, self.state)
        self.assertEqual([r["variant_id"] for r in plan["remove"]], [2])
        self.assertEqual([r["variant_id"] for r in plan["protected"]], [3])
        self.assertEqual(plan["matched"], 1)

    def test_bad_supplier_and_unlinked_variants_are_blocked(self):
        for skus, state in [([], self.state), ([{"sku_id": "other"}], self.state),
                            ([{}, {}], self.state), (self.skus, {1: {"ae_sku_id": None}})]:
            with self.assertRaises(HTTPException):
                plan_variant_cleanup(skus, state)

    def test_preview_and_stale_confirmation_do_not_write(self):
        with patch("app.variant_cleanup.shopify.get_variant_sync_state", return_value=self.state), \
             patch("app.variant_cleanup.shopify._shopify_request") as write:
            sync_variant_cleanup("123", self.skus)
            with self.assertRaises(HTTPException):
                sync_variant_cleanup("123", self.skus, apply=True, token="stale")
            write.assert_not_called()

    def test_only_confirmed_variant_is_deleted(self):
        token = plan_variant_cleanup(self.skus, self.state)["token"]
        after = {k: v for k, v in self.state.items() if k != 2}
        with patch("app.variant_cleanup.shopify.get_variant_sync_state", side_effect=[self.state, self.state, after]), \
             patch("app.variant_cleanup.shopify._h", return_value={}), \
             patch("app.variant_cleanup.shopify._shopify_request", return_value=Mock(status_code=200)) as write:
            result = sync_variant_cleanup("123", self.skus, apply=True, token=token)
        self.assertEqual(result["removed"], [2])
        self.assertEqual(write.call_args.args[0], "DELETE")
        self.assertTrue(write.call_args.args[1].endswith("/variants/2.json"))
        self.assertEqual(after[1]["price"], "654.94")

    def test_new_lock_after_confirmation_blocks_deletion(self):
        token = plan_variant_cleanup(self.skus, self.state)["token"]
        changed = {**self.state, 2: {**self.state[2], "locks": {"inventory": True}}}
        with patch("app.variant_cleanup.shopify.get_variant_sync_state", side_effect=[self.state, changed]), \
             patch("app.variant_cleanup.shopify._shopify_request") as write:
            with self.assertRaises(HTTPException):
                sync_variant_cleanup("123", self.skus, apply=True, token=token)
            write.assert_not_called()

    def test_deletion_failure_is_not_reported_as_success(self):
        token = plan_variant_cleanup(self.skus, self.state)["token"]
        with patch("app.variant_cleanup.shopify.get_variant_sync_state", return_value=self.state), \
             patch("app.variant_cleanup.shopify._h", return_value={}), \
             patch("app.variant_cleanup.shopify._shopify_request", return_value=Mock(status_code=500)):
            with self.assertRaises(HTTPException):
                sync_variant_cleanup("123", self.skus, apply=True, token=token)


if __name__ == "__main__":
    unittest.main()

import unittest
from unittest.mock import Mock, patch
from decimal import Decimal
from app import shopify


class MissingSupplierStockTests(unittest.TestCase):
    def setUp(self):
        self.green = dict(sku_id="g", label="Green", price="10", stock=6)
        self.orange = dict(sku_id="o", label="Orange", price="20", stock=4)
        self.state = {1: dict(ae_sku_id="g", label="Green", locks={"price": False}, price="10", price_increase=Decimal(0), supplier_history=None),
                      2: dict(ae_sku_id="o", label="Orange", locks={"price": False}, price="25", price_increase=Decimal(5), supplier_history=None)}
        self.variants = [dict(id=i, title=name, inventory_management="shopify", inventory_policy="deny") for i, name in [(1, "Green"), (2, "Orange")]]

    def test_only_known_missing_ids_are_classified(self):
        self.assertEqual(shopify.missing_supplier_variant_ids(self.state, [self.green], {1: self.green}), {2})
        for skus in ([], [dict(self.green, stock=None)], [dict(self.green, stock=-1)], [dict(self.green, price="NaN")], [self.green, self.green], [dict(self.green, sku_id="other")]):
            self.assertEqual(shopify.missing_supplier_variant_ids(self.state, skus, {}), set())
        state = {**self.state, 3: dict(ae_sku_id=None)}
        self.assertNotIn(3, shopify.missing_supplier_variant_ids(state, [self.green], {1: self.green}))

    def test_zero_stock_and_disable_backorders_without_price_changes(self):
        variant = dict(self.variants[1], inventory_policy="continue")
        response = Mock(json=lambda: {"variant": dict(variant, inventory_policy="deny")})
        with patch.object(shopify, "_h", return_value={}), \
             patch.object(shopify, "_shopify_request", return_value=response) as write, \
             patch.object(shopify, "set_variant_inventory_quantities", return_value=1) as stock:
            self.assertEqual(shopify.disable_missing_supplier_variants("123", [variant], {2}, set()), 1)
        self.assertEqual(write.call_args.kwargs["json"], {"variant": {"id": 2, "inventory_policy": "deny", "inventory_management": "shopify"}})
        stock.assert_called_once_with("123", {2: 0})

    def test_inventory_lock_prevents_all_missing_variant_writes(self):
        with patch.object(shopify, "_shopify_request") as write, patch.object(shopify, "set_variant_inventory_quantities") as stock:
            self.assertEqual(shopify.disable_missing_supplier_variants("123", self.variants, {2}, {2}), 0)
        write.assert_not_called(); stock.assert_not_called()

    def test_missing_variant_no_longer_blocks_price_sync(self):
        with patch.object(shopify, "get_variant_sync_state", return_value=self.state), \
             patch.object(shopify, "_match_supplier_variants", return_value={1: self.green}), \
             patch("app.price_history.observe_supplier_price", return_value=None), \
             patch.object(shopify, "bulk_update_variant_prices") as write:
            self.assertEqual(shopify.update_shopify_product_prices_with_skus("123", [self.green]), "unchanged")
        write.assert_not_called()
        self.assertEqual(self.state[2]["price_increase"], Decimal(5))

    def test_inventory_disables_missing_and_restores_returned_sku(self):
        for skus, expected in [([self.green], [{2: 0}, {1: 6}]), ([self.green, self.orange], [{1: 6, 2: 4}])]:
            responses = [Mock(json=lambda: {"product": {"variants": self.variants}}), Mock(json=lambda: {"locations": [{"id": 99}]})]
            with patch.object(shopify, "_shopify_request", side_effect=responses), \
                 patch.object(shopify, "_h", return_value={}), \
                 patch.object(shopify, "get_variant_sync_state", return_value=self.state), \
                 patch.object(shopify, "get_locked_variant_ids", return_value=set()), \
                 patch.object(shopify, "set_variant_inventory_quantities", side_effect=lambda pid, targets: len(targets)) as stock:
                self.assertTrue(shopify.update_shopify_product_inventory_with_skus("123", skus, strict=True))
            self.assertEqual([call.args[1] for call in stock.call_args_list], expected)


if __name__ == "__main__":
    unittest.main()

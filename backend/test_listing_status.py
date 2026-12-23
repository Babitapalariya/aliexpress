"""Availability regressions; no live supplier, database or Shopify writes."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from app.listing_status import is_listing_dead
from app.models import ImportedProduct


class ListingStatusTests(unittest.TestCase):
    def test_real_item_is_active_even_with_zero_inventory(self):
        for stock in (48, 0, None):
            self.assertFalse(is_listing_dead({"product_id": "3256808529128327",
                "sale_price": "4.45", "skus": [], "total_stock": stock}))

    def test_variant_price_alone_confirms_active(self):
        self.assertFalse(is_listing_dead({"product_id": "123", "skus": [
            {"sale_price": None, "price": "4.45"}]}))

    def test_only_explicit_unsaleable_response_confirms_dead(self):
        self.assertTrue(is_listing_dead({"aliexpress_ds_product_get_response": {
            "rsp_code": 604, "rsp_msg": "All SKU Unsaleable"}}))

    def test_errors_and_missing_prices_are_unknown_not_dead_or_alive(self):
        responses = [None, {}, {"error_response": {"code": "timeout"}},
            {"product_id": "123", "skus": []},
            {"sale_price": "4.45", "skus": []},
            {"aliexpress_ds_product_get_response": {"rsp_code": 500}},
            {"aliexpress_ds_product_get_response": {"rsp_code": 604, "rsp_msg": "Unknown"}}]
        for price in (None, "", "NaN", "Infinity", "0", "-1", "bad"):
            responses.append({"product_id": "123", "sale_price": price, "skus": []})
        for raw in responses:
            with self.subTest(raw=raw), self.assertRaises(HTTPException) as error:
                is_listing_dead(raw)
            self.assertEqual(error.exception.status_code, 502)

    def load_sync(self, raw, resume=False):
        product = SimpleNamespace(id=113, aliexpress_id="3256808529128327",
            shopify_product_id=None, track_price=True, price_mode="manual",
            is_dead_listing=True, price_increase=0)
        db = Mock()
        db.query.return_value.filter.return_value.first.return_value = product
        ns = {"__package__": "app", "ImportedProduct": ImportedProduct,
            "get_product": Mock(return_value=raw), "is_listing_dead": is_listing_dead,
            "_resume_variant_price_sync": Mock(return_value=resume)}
        tree = ast.parse(Path("app/main.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "sync_product_price")
        for arg in node.args.args:
            arg.annotation = None
        exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), ns)
        return product, db, ns["sync_product_price"]

    def test_manual_price_product_recovers_without_changing_price_mode(self):
        product, db, sync = self.load_sync({"product_id": "3256808529128327",
            "sale_price": "4.45", "skus": [{"price": "4.45"}]})
        self.assertFalse(sync(113, db))
        self.assertFalse(product.is_dead_listing)
        self.assertEqual(product.price_mode, "manual")
        db.commit.assert_called_once()

    def test_unknown_response_preserves_existing_status_and_stock(self):
        for previous in (True, False):
            product, db, sync = self.load_sync({})
            product.is_dead_listing = previous
            with patch("app.shopify.set_product_out_of_stock") as zero:
                with self.assertRaises(HTTPException):
                    sync(113, db)
                zero.assert_not_called()
            self.assertEqual(product.is_dead_listing, previous)
            db.commit.assert_not_called()

    def test_normal_sync_clears_flag_and_updates_cached_stock(self):
        product, db, sync = self.load_sync({"product_id": "3256808529128327",
            "sale_price": "4.45", "skus": [{"price": "4.45"}], "total_stock": 48}, resume=True)
        sync(113, db)
        self.assertFalse(product.is_dead_listing)
        self.assertEqual(product.total_stock, 48)


if __name__ == "__main__":
    unittest.main()

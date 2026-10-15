from django.test import TestCase

from .models import CatalogueItem


class CatalogueItemModelTests(TestCase):
    def test_defaults_to_goods_and_active(self):
        item = CatalogueItem.objects.create(name="A4 Printing Paper")

        self.assertEqual(item.type, CatalogueItem.ItemType.GOODS)
        self.assertTrue(item.is_active)
        self.assertEqual(str(item), "A4 Printing Paper")

    def test_items_are_ordered_by_name(self):
        CatalogueItem.objects.create(name="Zebra Pens")
        CatalogueItem.objects.create(name="Air Conditioner Servicing")

        names = list(CatalogueItem.objects.values_list("name", flat=True))

        self.assertEqual(names, ["Air Conditioner Servicing", "Zebra Pens"])

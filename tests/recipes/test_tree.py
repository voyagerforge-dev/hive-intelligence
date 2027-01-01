"""Intent: the requests page lists a folder's recipes as a tree of areas and processes, and a tree
that points nowhere is refused."""
import pytest

from hive.recipes import RecipeError
from hive.recipes.load import read_folder

from .conftest import SAMPLE, change


def test_a_variant_is_found_in_its_area_and_process():
    folder = read_folder(SAMPLE)
    area, process = folder.process_of("inbound-shipment", "urgent")
    assert (area["title"], process["title"]) == ("Inbound", "Receive a shipment")
    assert [entry["title"] for entry in process["entries"]] == [
        "Standard shipment", "Urgent shipment", "Shipment from a paper note"]


def test_a_folder_without_a_tree_lists_no_process(folder_copy):
    (folder_copy / "tree.yaml").unlink()
    folder = read_folder(folder_copy)
    assert folder.tree == ()
    assert folder.process_of("inbound-shipment", "standard") is None


@pytest.mark.parametrize(("old", "new", "words"), [
    ("variant: urgent}", "variant: express}",
     "tree.yaml: inbound: receive-shipment: Urgent shipment: names no recipe and variant"),
    ("recipe: cartons, variant: loose", "recipe: pallets, variant: loose", "names no recipe and variant"),
    ("recipe: inbound-shipment, variant: urgent", "recipe: inbound-shipment", "names no recipe and variant"),
    ("            summary: Type it in the warehouse system. The example API takes no paper note.\n", "",
     "an entry without a recipe needs a summary that says why"),
    ("title: Urgent shipment,", "titel: Urgent shipment,", "unknown keys: titel"),
    ("- title: Shipment from a paper note",
     ("- recipe: null\n            variant: null\n"
      "            title: Shipment from a paper note"), "names no recipe and variant"),
    ("  - id: stock", "  - id: inbound", "the entry inbound is twice"),
    (("      - id: cartons\n        title: Put stock in cartons\n        entries:\n"
      "          - {title: Loose stock in cartons, recipe: cartons, variant: loose}\n"),
     "      - id: cartons\n        title: Put stock in cartons\n        entries: []\n",
     "needs a title and entries"),
])
def test_a_tree_that_cannot_be_listed_is_refused_and_named(folder_copy, old, new, words):
    change(folder_copy, "tree.yaml", old, new)
    with pytest.raises(RecipeError) as refusal:
        read_folder(folder_copy)
    assert words in str(refusal.value)

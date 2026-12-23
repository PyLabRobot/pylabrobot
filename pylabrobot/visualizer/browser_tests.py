"""The 2D page in a real browser: what Python serializes for a deck is what the page draws.

Skipped where there is no Chrome to drive, so it is a no-op on a computer without one.
"""

import json
import unittest

from pylabrobot.resources import Coordinate, Deck, Resource
from pylabrobot.resources.hamilton import STARDeck
from pylabrobot.visualizer import Visualizer
from pylabrobot.visualizer3D.browser_tests import CHROME, Browser


@unittest.skipUnless(CHROME, "no headless browser to drive")
class HamiltonDeckBrowserTests(unittest.IsolatedAsyncioTestCase):
  """A Hamilton deck, served by a real `Visualizer` to a real page."""

  async def test_a_star_deck_draws_its_tracks(self) -> None:
    """One line per track plus one closing the last, numbered, and shown in the attribute panel."""
    vis = Visualizer(STARDeck(), ws_port=0, fs_port=0, open_browser=False)
    await vis.setup()
    self.addAsyncCleanup(vis.stop)
    async with Browser() as browser:
      await browser.open(f"http://{vis.host}:{vis.fs_port}/")
      try:
        await browser.settle("document.readyState === 'complete'", 30)
      except AssertionError:
        self.skipTest("a CDN the page loads from has not answered after 30 s")
      if not await browser.evaluate("typeof Konva !== 'undefined'"):
        self.skipTest("the page loads Konva from a CDN, which cannot be reached from here")
      await browser.settle("getDeck()?.mainShape !== undefined", 30)
      labels = await browser.evaluate(
        "getDeck().mainShape.find('Text').map((t) => Number(t.text()))"
      )
      self.assertEqual(labels, [1, *range(5, 55, 5)])
      self.assertEqual(await browser.evaluate("getDeck().mainShape.find('Line').length"), 55)
      panel = await browser.evaluate("getUmlAttributes(getDeck())")
      self.assertIn({"key": "num_tracks", "value": 54}, panel)


@unittest.skipUnless(CHROME, "no headless browser to drive")
class ResourceSearchTests(unittest.IsolatedAsyncioTestCase):
  """Search the resources displayed by the 2D viewer."""

  async def test_search_by_model(self) -> None:
    """Match terms across fields and rank an exact model above a partial name."""
    deck = Deck(size_x=200, size_y=100, size_z=50)
    for x, name, model in [(10, "MX42 spare", None), (60, "left", "MX42"), (110, "right", "MX42")]:
      item = Resource(name=name, size_x=20, size_y=20, size_z=10, model=model)
      deck.assign_child_resource(item, location=Coordinate(x, 10, 0))
    vis = Visualizer(deck, ws_port=0, fs_port=0, open_browser=False)
    await vis.setup()
    self.addAsyncCleanup(vis.stop)
    async with Browser() as browser:
      await browser.open(f"http://{vis.host}:{vis.fs_port}/")
      await browser.settle("document.readyState === 'complete'", 30)
      if not await browser.evaluate("typeof Konva !== 'undefined'"):
        self.skipTest("the page loads Konva from a CDN, which cannot be reached from here")
      await browser.settle("getDeck()?.children.length === 3", 30)

      async def search(query: str) -> list[str]:
        """Return result names in their displayed order."""
        return await browser.evaluate(
          f"""(() => {{
            const input = document.getElementById("search-input");
            input.value = {json.dumps(query)};
            input.dispatchEvent(new Event("input"));
            return Array.from(document.querySelectorAll("#search-results .tree-node-name"),
              node => node.textContent);
          }})()"""
        )

      self.assertEqual(await search("mx42"), ["left", "right", "MX42 spare"])
      title = await browser.evaluate(
        "document.querySelector('#search-results .tree-node-name').title"
      )
      self.assertIn("MX42", title)
      self.assertEqual(await search("m4 right"), ["right"])
      self.assertEqual(await search("MX42 left"), ["left"])
      self.assertEqual(await search("resource spare"), ["MX42 spare"])
      self.assertEqual(await search("mx42 missing"), [])
      self.assertEqual(await search("  "), [])

from pathlib import Path
import copy
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path.cwd()))
from project.agents.react import GameTools,compact_observation

class WaterFeedbackChecks(unittest.TestCase):
    def game(self,water=0,bottomless=False,refill=False,selected=2):
        proxy=Mock();proxy.use.return_value=None
        game=GameTools(proxy)
        game.last_state={'player':{'position':{'x':10,'y':10},'currentinventory':{'index':selected}},
            'watering':{'version':1,'cans':[{'slot':2,'water_left':water,'capacity':40,'is_bottomless':bottomless}],
                        'refill_tiles':[[11,10]] if refill else []},'surroundingsdata':[]}
        return proxy,game

    def test_empty_can_fails_without_sending_action(self):
        proxy,game=self.game()
        result=game.execute('use',{'direction':1})
        self.assertFalse(result['ok']);self.assertTrue(result['refill_required'])
        self.assertEqual(result['error_code'],'watering_can_empty')
        proxy.use.assert_not_called()

    def test_refill_at_adjacent_water_is_allowed_even_when_empty(self):
        proxy,game=self.game(refill=True)
        self.assertTrue(game.execute('use',{'direction':1})['ok'])
        proxy.use.assert_called_once_with(direction=1)

    def test_refill_requires_facing_water(self):
        proxy,game=self.game(refill=True)
        self.assertFalse(game.execute('use',{'direction':0})['ok'])
        proxy.use.assert_not_called()

    def test_nonempty_bottomless_and_other_tools_are_allowed(self):
        for options in [{'water':1},{'bottomless':True},{'selected':0}]:
            with self.subTest(options=options):
                proxy,game=self.game(**options)
                self.assertTrue(game.execute('use',{'direction':0})['ok'])
                proxy.use.assert_called_once()

    def test_unknown_water_is_not_reported_as_empty(self):
        proxy,game=self.game();game.last_state.pop('watering')
        self.assertTrue(game.execute('use',{'direction':0})['ok'])
        proxy.use.assert_called_once()

    def test_compact_observation_preserves_water_level_and_targets(self):
        _,game=self.game(refill=True)
        before=copy.deepcopy(game.last_state)
        compact=compact_observation(before)
        self.assertEqual(compact['watering'],before['watering'])
        self.assertEqual(before,game.last_state)

if __name__=='__main__':unittest.main()

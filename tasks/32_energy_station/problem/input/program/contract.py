"""Business constants that are not printed on the equipment attachment.

Time series, nameplate limits, tank bounds and tariffs live in the instance.
These coefficients are the operating rules.
"""

FC_ELECTRIC_KWH_PER_KG = 15.0
FC_HEAT_KWH_PER_KG = 18.75
HP_COOL_COP = 5.5
HP_HEAT_COP = 3.54
ELECTROLYZER_KG_PER_KWH = 0.0182
BOILER_HEAT_PER_KWH = 0.9
TANK_LOSS = 0.001
# 500 t of water, kWh per degree: 4.2 kJ/kg/K.
TANK_KWH_PER_DEGREE = 4200 / 3.6 / 1_000_000 * 500_000
TOLERANCE = 1e-3

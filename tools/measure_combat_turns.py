"""Mide la dificultad real de un combate en **turnos**, no en un ratio de
poder abstracto: cuántos turnos le hace falta al jugador para matar a cada
enemigo, y cuántos le haría falta al enemigo para matar al jugador, en el
momento exacto en que se lo encontraría jugando con normalidad (nivel +
equipo acumulados hasta ese punto de la cadena, un combate por enemigo).

Usa las mismas fórmulas del motor de combate real (`resolve_hit()`,
`apply_mitigation()`) pero en valor esperado en vez de tirar dados, así el
resultado es determinista y rápido de iterar. Ignora mecánicas especiales de
cada enemigo (autocuración, golpes extra, estados) — es una primera pasada
para calibrar vida/ataque base, no una simulación completa turno a turno.

    python tools/measure_combat_turns.py --zone los_yermos
    python tools/measure_combat_turns.py --zone los_yermos --enemy-hp-scale 1.0 1.8 --enemy-atk-scale 1.0 3.2

    # proponer (y con --apply, escribir) vida/ataque para clavar unos turnos objetivo
    python tools/measure_combat_turns.py --zone los_yermos --zone bosque_de_los_susurros
        --propose-zone bosque_de_los_susurros --target-kill 7 12 --target-cost 0.4 0.9 [--apply]
    (en una sola línea; aquí partido por legibilidad)

No forma parte del juego — herramienta de diseño, igual que
`characters/power_budget.py` y `tools/measure_player_power.py` (de donde
reutiliza el bucle de progresión nivel + equipo).
"""

import argparse
import builtins
import inspect
import os
import re
from pathlib import Path

os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

from valeterna.characters.classes import CharClass, starting_stats
from valeterna.characters.player import Player
from valeterna.characters.stats import DEFENSE_SOFTENING
from valeterna.items.equipment import Armor, Weapon
from valeterna.ui.menus import _get_enemy_instance
from valeterna.world.map import ZONE_ORDER, ZONES

_print = builtins.print


def _silent(*_a, **_k) -> None:
    pass


_BASE_STAT_BY_SLOT = {
    "casco": "max_health",
    "peto": "defense",
    "hombreras": "precision",
    "brazales": "crit_chance",
    "guantes": "crit_damage",
    "cinturon": "defense",
    "perneras": "evasion",
    "botas": "speed",
    "anillo": "crit_damage",
    "amuleto": "magic_resist",
}


def _armor_score(item: Armor) -> float:
    return getattr(item, _BASE_STAT_BY_SLOT[item.slot])


def _hit_chance(attacker_precision: float, defender_evasion: float) -> float:
    return max(5.0, min(100.0, 100.0 + attacker_precision - defender_evasion)) / 100.0


def _expected_damage(mean_atk: float, mitigation: float, crit_chance: float, crit_damage: float) -> float:
    mitigation = max(0.0, mitigation)
    mitigated = mean_atk * DEFENSE_SOFTENING / (mitigation + DEFENSE_SOFTENING)
    crit_factor = 1 + crit_chance * (crit_damage - 1)
    return mitigated * crit_factor


def turns_to_kill_enemy(player: Player, enemy) -> float:
    lo, hi = player.get_attack_range()
    mean_atk = (lo + hi) / 2
    dmg = _expected_damage(mean_atk, enemy.stats.armor, player.get_total_crit_chance(), player.get_total_crit_damage())
    hit = _hit_chance(player.get_total_precision(), enemy.stats.evasion)
    dmg_per_turn = dmg * hit
    return enemy.stats.max_health / dmg_per_turn if dmg_per_turn > 0 else float("inf")


def turns_to_kill_player(player: Player, enemy) -> float:
    mean_atk = (enemy.stats.min_atk + enemy.stats.max_atk) / 2
    dmg = _expected_damage(mean_atk, player.get_total_armor(), enemy.stats.crit_chance, enemy.stats.crit_damage)
    hit = _hit_chance(enemy.stats.precision, player.get_total_evasion())
    dmg_per_turn = dmg * hit
    return player.stats.max_health / dmg_per_turn if dmg_per_turn > 0 else float("inf")


def speed_ratio(player: Player, enemy) -> float:
    """Acciones del jugador por cada acción del enemigo (sistema ATB: la
    frecuencia de turno es proporcional a la velocidad). Con ~26-40 de
    velocidad frente a 8-17 el jugador actúa 2-4 veces por cada turno enemigo,
    algo que `turns_to_kill_*` por sí solos no ven — la primera versión de esta
    herramienta lo ignoraba y por eso sobrestimaba lo peligrosos que eran los
    enemigos (ver TODO.md)."""
    return player.get_total_speed() / enemy.stats.speed


def hp_cost(kill_turns: float, die_turns: float, ratio: float) -> float:
    """Fracción de la vida máxima del jugador que se pierde, de media, en una
    pelea de "solo atacar": el enemigo tarda `kill_turns / ratio` acciones
    suyas en caer, y necesita `die_turns` para matar al jugador. 0.5 = pierde
    la mitad de la vida; ≥ 1 = de media muere."""
    return (kill_turns / ratio) / die_turns if die_turns > 0 else float("inf")


def _fight_and_equip(player: Player, enemy_name: str, weapon_dmg: dict, ring_state: list) -> None:
    enemy = _get_enemy_instance(enemy_name)
    gold = (enemy.gold_min + enemy.gold_max) / 2
    player.gain_experience(round(gold * 2))
    for item, _prob in enemy.drop_table():
        if isinstance(item, Weapon):
            if item.damage > weapon_dmg["dmg"]:
                weapon_dmg["dmg"] = item.damage
                player.equipped_weapon = item
        elif isinstance(item, Armor):
            if item.slot == "anillo":
                ring_state.append(item)
                ring_state.sort(key=lambda a: a.crit_damage, reverse=True)
                del ring_state[2:]
                player.equipped_armor["anillo1"] = ring_state[0] if len(ring_state) > 0 else None
                player.equipped_armor["anillo2"] = ring_state[1] if len(ring_state) > 1 else None
            else:
                current = player.equipped_armor.get(item.slot)
                if current is None or _armor_score(item) >= _armor_score(current):
                    item.use(player, target_slot=item.slot)


def simulate(
    zone_ids: list[str] | None = None,
    enemy_hp_scale: tuple[float, float] = (1.0, 1.0),
    enemy_atk_scale: tuple[float, float] = (1.0, 1.0),
    enemy_speed_scale: float = 1.0,
) -> list[dict]:
    """Progresión de "un combate por enemigo" (nivel + equipo acumulados con
    normalidad), midiendo los turnos esperados justo antes de cada combate —
    la dificultad tal como la sentiría el jugador la primera vez que se
    encuentra a ese enemigo. `enemy_hp_scale`/`enemy_atk_scale` son
    `(tier1, tier10)`: el multiplicador temporal (sin tocar los archivos de
    enemigo) se interpola linealmente entre el primer y el último tier de
    cada zona, para no castigar el primer combate igual que el último.
    `enemy_speed_scale` es un único factor para todos (la velocidad del
    jugador crece 1.6 por nivel: sin subir también la de los enemigos, el
    jugador actúa 3-5 veces por cada turno enemigo y solo un ataque enorme
    los hace peligrosos)."""
    builtins.print = _silent
    try:
        player = Player("Sim", starting_stats(CharClass.VAGABUNDO), char_class=CharClass.VAGABUNDO)
        weapon_dmg = {"dmg": 0}
        ring_state: list = []
        rows = []

        for zone_id in ZONE_ORDER:
            zone = ZONES[zone_id]
            if not zone.enemies or (zone_ids and zone_id not in zone_ids):
                continue

            n = len(zone.enemies)
            for tier, name in enumerate(zone.enemies, start=1):
                frac = (tier - 1) / (n - 1) if n > 1 else 0.0
                hp_scale = enemy_hp_scale[0] + (enemy_hp_scale[1] - enemy_hp_scale[0]) * frac
                atk_scale = enemy_atk_scale[0] + (enemy_atk_scale[1] - enemy_atk_scale[0]) * frac

                enemy = _get_enemy_instance(name)
                file_speed = enemy.stats.speed
                enemy.stats.speed = max(1, round(file_speed * enemy_speed_scale))
                enemy.stats.max_health = round(enemy.stats.max_health * hp_scale)
                enemy.stats.health = enemy.stats.max_health
                enemy.stats.min_atk = round(enemy.stats.min_atk * atk_scale)
                enemy.stats.max_atk = round(enemy.stats.max_atk * atk_scale)

                rows.append(
                    {
                        "zone": zone.name,
                        "tier": tier,
                        "enemy": name,
                        "level": player.level,
                        "turns_to_kill_enemy": turns_to_kill_enemy(player, enemy),
                        "turns_to_kill_player": turns_to_kill_player(player, enemy),
                        "speed_ratio": speed_ratio(player, enemy),
                        "hp_cost": hp_cost(
                            turns_to_kill_enemy(player, enemy),
                            turns_to_kill_player(player, enemy),
                            speed_ratio(player, enemy),
                        ),
                        "zone_id": zone_id,
                        "zone_size": n,
                        "file_speed": file_speed,
                        "speed": enemy.stats.speed,
                        "max_health": enemy.stats.max_health,
                        "min_atk": enemy.stats.min_atk,
                        "max_atk": enemy.stats.max_atk,
                        "source_file": inspect.getsourcefile(type(enemy)),
                    }
                )
                _fight_and_equip(player, name, weapon_dmg, ring_state)
        return rows
    finally:
        builtins.print = _print


def _ramp(ramp: tuple[float, float], tier: int, zone_size: int) -> float:
    frac = (tier - 1) / (zone_size - 1) if zone_size > 1 else 0.0
    return ramp[0] + (ramp[1] - ramp[0]) * frac


ELITE_TIERS = (5, 7, 9)


def propose(
    rows: list[dict],
    kill_ramp: tuple[float, float],
    cost_ramp: tuple[float, float],
    elite_factor: float = 1.0,
    guardian_cost: float | None = None,
    skip_tiers: tuple[int, ...] = (),
) -> list[dict]:
    """Para cada fila, la vida y el ataque que harían falta para clavar los
    objetivos (rampas `(tier1, tier10)`): turnos que tarda el jugador en
    matarlo (fija la vida) y fracción de su vida que cuesta la pelea de media
    (fija el ataque, ya con la velocidad ATB metida en la cuenta). Los élites
    (tiers 5, 7 y 9) multiplican su coste objetivo por `elite_factor`, el
    guardián (último tier) puede fijarse aparte con `guardian_cost`, y
    `skip_tiers` deja fuera enemigos que no se quieren tocar (p. ej. el
    Goblin, cuyo primer combate debe seguir siendo fácil). Todo es
    lineal en la vida / en el daño del enemigo, así que el reescalado es
    exacto en un solo paso (salvo el redondeo a enteros)."""
    proposals = []
    for r in rows:
        if r["tier"] in skip_tiers:
            continue
        target_kill = _ramp(kill_ramp, r["tier"], r["zone_size"])
        target_cost = _ramp(cost_ramp, r["tier"], r["zone_size"])
        if r["tier"] in ELITE_TIERS:
            target_cost *= elite_factor
        if guardian_cost is not None and r["tier"] == r["zone_size"]:
            target_cost = guardian_cost
        hp_scale = target_kill / r["turns_to_kill_enemy"]
        atk_scale = target_cost * r["turns_to_kill_player"] * r["speed_ratio"] / target_kill
        proposals.append(
            {
                **r,
                "target_kill": target_kill,
                "target_cost": target_cost,
                "new_speed": r["speed"],
                "new_max_health": max(1, round(r["max_health"] * hp_scale)),
                "new_min_atk": max(1, round(r["min_atk"] * atk_scale)),
                "new_max_atk": max(1, round(r["max_atk"] * atk_scale)),
            }
        )
    return proposals


_STATS_RE = re.compile(r"(Stats\(\s*)(\d+)(\s*,\s*)(\d+)(\s*,\s*)(\d+)(\s*,\s*)(\d+)(\s*,)")


def apply_proposal(prop: dict) -> bool:
    """Reescribe vida/vida máx./ataque mín./ataque máx. (los 4 primeros
    argumentos posicionales de `Stats(...)`) en el archivo del enemigo. Solo
    escribe si el archivo tiene un único `Stats(...)` y los valores de ahora
    coinciden con los que se midieron — si no, avisa y no toca nada."""
    path = Path(prop["source_file"])
    text = path.read_text(encoding="utf-8")
    matches = list(_STATS_RE.finditer(text))
    if len(matches) != 1:
        print(f"  ! {prop['enemy']}: {len(matches)} Stats(...) en {path.name}, no se toca")
        return False
    m = matches[0]
    old = (int(m.group(2)), int(m.group(4)), int(m.group(6)), int(m.group(8)))
    expected = (prop["max_health"], prop["max_health"], prop["min_atk"], prop["max_atk"])
    if old != expected:
        print(f"  ! {prop['enemy']}: valores actuales {old} != medidos {expected}, no se toca")
        return False
    new = (prop["new_max_health"], prop["new_max_health"], prop["new_min_atk"], prop["new_max_atk"])
    replaced = f"{m.group(1)}{new[0]}{m.group(3)}{new[1]}{m.group(5)}{new[2]}{m.group(7)}{new[3]}{m.group(9)}"
    new_text = text[: m.start()] + replaced + text[m.end() :]
    if prop["new_speed"] != prop["file_speed"]:
        speed_re = re.compile(r"(speed=)(\d+)")
        # Solo dentro de la llamada a `Stats(...)`: un drop (Armor/Weapon) puede
        # llevar su propio `speed=`.
        end = new_text.find("gold_min", m.start())
        speed_matches = list(speed_re.finditer(new_text, m.start(), end if end != -1 else len(new_text)))
        if len(speed_matches) != 1 or int(speed_matches[0].group(2)) != prop["file_speed"]:
            print(f"  ! {prop['enemy']}: no encuentro un único speed={prop['file_speed']}, no se toca")
            return False
        sm = speed_matches[0]
        new_text = new_text[: sm.start()] + f"{sm.group(1)}{prop['new_speed']}" + new_text[sm.end() :]
    path.write_text(new_text, encoding="utf-8")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--zone", action="append", dest="zones", help="Limita a esta zona (repetible). Por defecto, todas."
    )
    parser.add_argument("--enemy-hp-scale", type=float, nargs=2, default=[1.0, 1.0], metavar=("TIER1", "TIER10"))
    parser.add_argument("--enemy-atk-scale", type=float, nargs=2, default=[1.0, 1.0], metavar=("TIER1", "TIER10"))
    parser.add_argument(
        "--enemy-speed-scale",
        type=float,
        default=1.0,
        help="Multiplica la velocidad de los enemigos (con --apply se escribe en los archivos).",
    )
    parser.add_argument(
        "--propose-zone",
        help="Calcula la vida/ataque que clavan los turnos objetivo para esta zona (hay que incluirla, y las "
        "anteriores, en --zone para que el jugador llegue con su progresión real).",
    )
    parser.add_argument("--target-kill", type=float, nargs=2, metavar=("TIER1", "TIER10"))
    parser.add_argument(
        "--target-cost",
        type=float,
        nargs=2,
        metavar=("TIER1", "TIER10"),
        help="Fracción de la vida del jugador que cuesta de media la pelea (0.4 = un 40%%).",
    )
    parser.add_argument(
        "--elite-factor", type=float, default=1.0, help="Multiplica el coste objetivo de los tiers 5/7/9."
    )
    parser.add_argument("--guardian-cost", type=float, help="Coste objetivo fijo del último tier de la zona.")
    parser.add_argument("--skip-tier", type=int, action="append", default=[], help="No propone cambios para este tier.")
    parser.add_argument("--apply", action="store_true", help="Con --propose-zone: escribe los valores en los archivos.")
    args = parser.parse_args()

    rows = simulate(
        zone_ids=args.zones,
        enemy_hp_scale=tuple(args.enemy_hp_scale),
        enemy_atk_scale=tuple(args.enemy_atk_scale),
        enemy_speed_scale=args.enemy_speed_scale,
    )

    if args.propose_zone:
        if not (args.target_kill and args.target_cost):
            parser.error("--propose-zone necesita --target-kill y --target-cost")
        zone_rows = [r for r in rows if r["zone_id"] == args.propose_zone]
        proposals = propose(
            zone_rows,
            tuple(args.target_kill),
            tuple(args.target_cost),
            elite_factor=args.elite_factor,
            guardian_cost=args.guardian_cost,
            skip_tiers=tuple(args.skip_tier),
        )
        print(
            f"Objetivo: turnos para matarlo {args.target_kill[0]}->{args.target_kill[1]}, "
            f"coste de vida por pelea {args.target_cost[0]:.0%}->{args.target_cost[1]:.0%}\n"
        )
        print(f"{'Tier':>4s} {'Enemigo':32s} {'Nivel':>5s} {'Vel':>7s} {'Vida':>13s} {'Ataque':>17s}")
        for p in proposals:
            print(
                f"{p['tier']:>4d} {p['enemy']:32s} {p['level']:>5d} "
                f"{p['file_speed']:>3d}->{p['speed']:<3d} "
                f"{p['max_health']:>5d}->{p['new_max_health']:<5d}  "
                f"{p['min_atk']:>3d}-{p['max_atk']:<3d}->{p['new_min_atk']:>3d}-{p['new_max_atk']:<3d}"
            )
        if args.apply:
            ok = sum(apply_proposal(p) for p in proposals)
            print(f"\nEscritos {ok}/{len(proposals)} archivos de enemigo.")
        return

    hp_lo, hp_hi = args.enemy_hp_scale
    atk_lo, atk_hi = args.enemy_atk_scale
    print(f"Escala probada: vida x{hp_lo}->x{hp_hi}, ataque x{atk_lo}->x{atk_hi}\n")
    print(
        f"{'Zona':28s} {'Tier':>4s} {'Enemigo':32s} {'Nivel':>5s} {'Lo mato en':>11s} {'Me mata en':>11s} "
        f"{'Vel PJ/enem':>12s} {'Coste de vida':>14s}"
    )
    for r in rows:
        print(
            f"{r['zone']:28s} {r['tier']:>4d} {r['enemy']:32s} {r['level']:>5d} "
            f"{r['turns_to_kill_enemy']:>11.1f} {r['turns_to_kill_player']:>11.1f} "
            f"{r['speed_ratio']:>11.1f}x {r['hp_cost']:>13.0%}"
        )


if __name__ == "__main__":
    main()

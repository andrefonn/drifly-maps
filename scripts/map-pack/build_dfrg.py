#!/usr/bin/env python3
"""
Convert `joinville.osm.pbf` into DriFly's compact little-endian CSR binary road
graph `routing.dfrg` (DFRG v1 specification).

Features:
  - Filters drivable car/moto OSM highways (respecting access, oneway, roundabouts,
    tolls, unpaved surfaces, bridges, tunnels, links, maxspeed + BR urban defaults).
  - Splits ways at intersections & contracts pass-through degree-2 nodes into
    edge intermediate shape points (`geomLatE6`, `geomLngE6`) to preserve exact
    road curves with minimal RAM (~4 MB on Android).
  - Turn restrictions (`type=restriction`, via node; no_*/only_*, honouring `except=*`) and
    blocking `barrier=*` nodes are encoded as TOPOLOGY by splitting the affected junction into
    copies that only carry the allowed exits. The binary stays DFRG v1, so apps already in the
    field read the new packs and their node-based A* respects the prohibitions.
    Via-way restrictions are not represented yet (counted in the build log).
  - Adds average delays for traffic signals / stop / give_way / traffic calming to edge times.
  - Keeps only the largest Strongly Connected Component (iterative Tarjan SCC)
    so routing never snaps to disconnected islands or one-way traps.
  - Self-verifies by re-parsing `routing.dfrg` and running a Joinville A* sanity
    route (Terminal Central -> Aeroporto de Joinville).
"""
from __future__ import annotations

import heapq
import math
import re
import struct
import sys
import time
from collections import defaultdict
from pathlib import Path

import osmium

# Highway -> (roadClass 0..8, isLink, default_speed_kmh)
HIGHWAY_SPEC: dict[str, tuple[int, bool, float]] = {
    "motorway": (0, False, 100.0),
    "motorway_link": (0, True, 55.0),
    "trunk": (1, False, 80.0),
    "trunk_link": (1, True, 50.0),
    "primary": (2, False, 60.0),
    "primary_link": (2, True, 40.0),
    "secondary": (3, False, 50.0),
    "secondary_link": (3, True, 35.0),
    "tertiary": (4, False, 45.0),
    "tertiary_link": (4, True, 30.0),
    "residential": (5, False, 35.0),
    "living_street": (6, False, 20.0),
    "service": (6, False, 20.0),
    "unclassified": (7, False, 38.0),
    "track": (8, False, 20.0),
}

UNPAVED_SURFACES = {
    "unpaved",
    "dirt",
    "earth",
    "gravel",
    "fine_gravel",
    "pebblestone",
    "sand",
    "grass",
    "mud",
    "ground",
    "compacted",
    "clay",
    "woodchips",
}

BLOCKED_ACCESS = {
    "no",
    "private",
    "agricultural",
    "forestry",
    "military",
    "customers",
    # Uso exclusivo de outros veículos / autorização especial
    "psv",
    "bus",
    "taxi",
    "delivery",
    "permit",
    "emergency",
    "official",
    "restricted",
    "discouraged",
}
ALLOWED_ACCESS = {"yes", "permissive", "destination", "designated"}
EXCLUDED_SERVICE = {
    "driveway",
    "parking_aisle",
    "parking",
    "drive-through",
    "emergency_access",
    "private",
}

# Barreiras físicas que impedem carro/moto (salvo liberação explícita de acesso motorizado).
BLOCKING_BARRIERS = {
    "bollard",
    "block",
    "jersey_barrier",
    "chain",
    "planter",
    "fence",
    "wall",
    "spikes",
    "turnstile",
    "full-height_turnstile",
}
# Portões/cancelas: passáveis por padrão (convenção OSM, como no perfil de carro do OSRM);
# só bloqueiam com acesso restrito (access/motor_vehicle=private|no|...). Tratá-los como
# bloqueio mandava a rota contornar condomínios e empresas para chegar a um ponto lá dentro.

# Atrasos médios (segundos) somados ao tempo da aresta ao passar por estes nós.
# Calibrados junto com FLOW_FACTOR_URBAN no pacote de Joinville: semáforo 10 s + fluxo 0,86
# contava o trânsito urbano duas vezes e mandava Iririú -> Araquari dar 13 km de volta pela BR.
DELAY_TRAFFIC_SIGNALS_S = 8.0
DELAY_STOP_S = 3.0
DELAY_GIVE_WAY_S = 1.5
DELAY_TRAFFIC_CALMING_S = 2.0
TRAFFIC_CALMING_DELAY_VALUES = {
    "yes",
    "bump",
    "hump",
    "table",
    "cushion",
    "speed_bump",
    "speed_hump",
    "speed_table",
    "dip",
}

# Fator de fluxo urbano sobre a velocidade de referência (limite ou padrão da classe).
FLOW_FACTOR_HIGHWAY = 0.94  # motorway/trunk
FLOW_FACTOR_URBAN = 0.92

FLAG_ONEWAY = 0x0010
FLAG_ROUNDABOUT = 0x0020
FLAG_TOLL = 0x0040
FLAG_UNPAVED = 0x0080
FLAG_BRIDGE = 0x0100
FLAG_TUNNEL = 0x0200
FLAG_LINK = 0x0400

MAXSPEED_RE = re.compile(r"(\d+)")


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl * 0.5) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def parse_maxspeed_kmh(tags, default_speed: float, road_class: int) -> float:
    """Velocidade média de fluxo (km/h) da via.

    O mesmo fator de fluxo vale para o limite sinalizado (`maxspeed`) e para o padrão da classe.
    Antes só vias COM `maxspeed` levavam o redutor (0,86), e uma avenida `primary` bem mapeada com
    50 km/h ficava mais lenta (43) que uma `tertiary` sem tag (45): o A* fugia das avenidas.
    """
    factor = FLOW_FACTOR_HIGHWAY if road_class <= 1 else FLOW_FACTOR_URBAN
    raw = tags.get("maxspeed", "").strip().lower()
    if raw:
        m = MAXSPEED_RE.search(raw)
        if m:
            val = float(m.group(1))
            if "mph" in raw:
                val *= 1.60934
            if 10.0 <= val <= 130.0:
                val = min(val, 110.0)
                return max(12.0, val * factor)
    return max(12.0, default_speed * factor)


def access_value(tags) -> str:
    """Valor de acesso que vale para carro/moto: a tag mais específica presente ganha."""
    for key in ("motorcar", "motor_vehicle", "vehicle", "access"):
        val = tags.get(key, "").strip().lower()
        if val:
            return val
    return ""


def oneway_tag(tags) -> str:
    """Sentido único para veículos motorizados (`oneway:motor_vehicle` > `oneway:vehicle` > `oneway`)."""
    for key in ("oneway:motor_vehicle", "oneway:vehicle", "oneway"):
        val = tags.get(key, "").strip().lower()
        if val:
            return val
    return ""


def node_blocks_motor_traffic(tags) -> bool:
    """Barreira no nó impede carro/moto?

    - Qualquer barreira com acesso motorizado restrito (`access=private|no|...`) bloqueia.
    - Barreiras físicas (balizador, bloco, corrente...) bloqueiam, salvo acesso liberado.
    - Portões, cancelas, mata-burro, pedágio etc. sem restrição de acesso passam.
    """
    barrier = tags.get("barrier", "").strip().lower()
    if not barrier or barrier == "no":
        return False
    acc = access_value(tags)
    if acc in BLOCKED_ACCESS:
        return True
    if barrier in BLOCKING_BARRIERS:
        return acc not in ALLOWED_ACCESS
    if barrier == "kerb":
        # Meio-fio mapeado na via (travessia, rebaixado, rolled): passa. Só o meio-fio alto
        # explícito bloqueia (como no GraphHopper; o OSRM bloqueava e cortava ruas residenciais).
        return tags.get("kerb", "").strip().lower() == "raised" and acc not in ALLOWED_ACCESS
    return False


def node_delay_s(tags) -> float:
    """Atraso médio (s) de semáforo, PARE, preferencial e lombadas mapeados no nó."""
    delay = 0.0
    hw = tags.get("highway", "")
    if hw == "traffic_signals":
        delay += DELAY_TRAFFIC_SIGNALS_S
    elif hw == "stop":
        delay += DELAY_STOP_S
    elif hw == "give_way":
        delay += DELAY_GIVE_WAY_S
    if tags.get("traffic_calming", "").strip().lower() in TRAFFIC_CALMING_DELAY_VALUES:
        delay += DELAY_TRAFFIC_CALMING_S
    return delay


def is_drivable(tags: osmium.osm.TagList) -> bool:
    hw = tags.get("highway", "")
    if hw not in HIGHWAY_SPEC:
        return False

    # Acesso para carro/moto: a tag mais específica presente decide
    # (motorcar > motor_vehicle > vehicle > access).
    if access_value(tags) in BLOCKED_ACCESS:
        return False

    if hw == "service":
        svc = tags.get("service", "")
        if svc in EXCLUDED_SERVICE:
            return False
    if hw == "track":
        # Trilhas ruins não servem de atalho urbano.
        if tags.get("tracktype", "") in ("grade4", "grade5"):
            return False

    # Skip ferries/proposed/construction (already excluded by HIGHWAY_SPEC)
    if tags.get("area") == "yes" and tags.get("junction") not in ("roundabout", "circular"):
        return False

    return True


RESTRICTION_PROHIBITIVE = {"no_left_turn", "no_right_turn", "no_u_turn", "no_straight_on", "no_entry", "no_exit"}
RESTRICTION_MANDATORY = {"only_straight_on", "only_left_turn", "only_right_turn", "only_u_turn"}
RESTRICTION_EXEMPT_VEHICLES = {"motorcar", "motor_vehicle", "vehicle", "motorcycle"}


class RoadExtractor(osmium.SimpleHandler):
    """Memory-efficient extractor using C++ libosmium locations=True (only stores road nodes).

    A ordem de leitura do PBF é nós -> ways -> relações: os nós especiais (semáforo, PARE,
    lombada, barreira) ficam guardados antes das vias, e as restrições de conversão no fim.
    """

    def __init__(self) -> None:
        super().__init__()
        self.node_coords: dict[int, tuple[float, float]] = {}  # osm_id -> (lat, lng)
        # ways: list of (node_ids, flags, speed_kmh, oneway_dir, name, way_id)
        # oneway_dir: 0=both, 1=forward, -1=backward
        self.ways: list[tuple[list[int], int, float, int, str, int]] = []
        self.barrier_nodes: set[int] = set()
        self.node_delay_s: dict[int, float] = {}
        # (from_way, via_node, to_way, restriction_value) — ex.: "no_left_turn", "only_straight_on"
        self.restrictions: list[tuple[int, int, int, str]] = []
        self.skipped_via_way_restrictions = 0
        # (from_way, [via_ways em ordem], to_way, valor) — restrições cuja "via" é uma ou mais vias
        self.via_way_restrictions: list[tuple[int, list[int], int, str]] = []

    def node(self, n) -> None:
        tags = n.tags
        if not tags:
            return
        if "barrier" in tags and node_blocks_motor_traffic(tags):
            self.barrier_nodes.add(n.id)
        if "highway" in tags or "traffic_calming" in tags:
            d = node_delay_s(tags)
            if d > 0.0:
                self.node_delay_s[n.id] = d

    def relation(self, r) -> None:
        tags = r.tags
        if tags.get("type") != "restriction":
            return
        value = ""
        for key in ("restriction:motorcar", "restriction:motor_vehicle", "restriction"):
            v = tags.get(key, "").strip().lower()
            if v:
                value = v
                break
        if value not in RESTRICTION_PROHIBITIVE and value not in RESTRICTION_MANDATORY:
            return
        exempt = {x.strip().lower() for x in tags.get("except", "").split(";") if x.strip()}
        if exempt & RESTRICTION_EXEMPT_VEHICLES:
            return

        from_ways: list[int] = []
        to_ways: list[int] = []
        via_nodes: list[int] = []
        via_ways: list[int] = []
        for m in r.members:
            if m.role == "from" and m.type == "w":
                from_ways.append(m.ref)
            elif m.role == "to" and m.type == "w":
                to_ways.append(m.ref)
            elif m.role == "via":
                if m.type == "n":
                    via_nodes.append(m.ref)
                elif m.type == "w":
                    via_ways.append(m.ref)
        if via_ways:
            if via_nodes or not from_ways or not to_ways:
                self.skipped_via_way_restrictions += 1
                return
            for fw in from_ways:
                for tw in to_ways:
                    self.via_way_restrictions.append((fw, list(via_ways), tw, value))
            return
        if len(via_nodes) != 1 or not from_ways or not to_ways:
            return
        via = via_nodes[0]
        for fw in from_ways:
            for tw in to_ways:
                self.restrictions.append((fw, via, tw, value))

    def way(self, w: osmium.osm.Way) -> None:
        if not w.tags or not is_drivable(w.tags):
            return
        nids: list[int] = []
        for nr in w.nodes:
            if nr.location.valid():
                ref = nr.ref
                if ref not in self.node_coords:
                    self.node_coords[ref] = (nr.location.lat, nr.location.lon)
                nids.append(ref)
        if len(nids) < 2:
            return

        hw = w.tags.get("highway", "")
        road_class, is_link, def_speed = HIGHWAY_SPEC[hw]
        junction = w.tags.get("junction", "")
        is_roundabout = junction in ("roundabout", "circular")

        ow_tag = oneway_tag(w.tags)
        if ow_tag in ("yes", "true", "1"):
            oneway_dir = 1
        elif ow_tag in ("-1", "reverse"):
            oneway_dir = -1
        elif ow_tag in ("no", "false", "0"):
            oneway_dir = 0
        elif is_roundabout or hw in ("motorway", "motorway_link"):
            oneway_dir = 1
        else:
            oneway_dir = 0

        is_toll = w.tags.get("toll", "").lower() in ("yes", "true", "1")
        surface = w.tags.get("surface", "").lower()
        is_unpaved = hw == "track" or surface in UNPAVED_SURFACES
        is_bridge = w.tags.get("bridge", "").lower() not in ("", "no", "false", "0")
        is_tunnel = w.tags.get("tunnel", "").lower() not in ("", "no", "false", "0")

        flags = road_class & 0x0F
        if oneway_dir != 0:
            flags |= FLAG_ONEWAY
        if is_roundabout:
            flags |= FLAG_ROUNDABOUT
        if is_toll:
            flags |= FLAG_TOLL
        if is_unpaved:
            flags |= FLAG_UNPAVED
        if is_bridge:
            flags |= FLAG_BRIDGE
        if is_tunnel:
            flags |= FLAG_TUNNEL
        if is_link:
            flags |= FLAG_LINK

        speed = parse_maxspeed_kmh(w.tags, def_speed, road_class)
        if is_unpaved:
            speed = min(speed, 22.0)
        if is_roundabout:
            speed = min(speed, 28.0)

        name = w.tags.get("name", "").strip()
        ref = w.tags.get("ref", "").strip()
        if not name and ref:
            name = ref
        elif name and ref and road_class <= 1 and ref not in name:
            name = f"{ref} ({name})"

        self.ways.append((nids, flags, speed, oneway_dir, name, w.id))


def largest_scc(node_count: int, adj: list[list[int]]) -> set[int]:
    """Iterative Tarjan's Strongly Connected Components — safe for large graphs."""
    index_counter = 0
    indices = [-1] * node_count
    lowlink = [0] * node_count
    on_stack = [False] * node_count
    tarjan_stack: list[int] = []
    best_scc: list[int] = []

    for start in range(node_count):
        if indices[start] != -1:
            continue
        # Call stack: (node, neighbor_idx)
        call_stack: list[tuple[int, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack[start] = True

        while call_stack:
            v, ni = call_stack[-1]
            nbrs = adj[v]
            if ni < len(nbrs):
                call_stack[-1] = (v, ni + 1)
                w = nbrs[ni]
                if indices[w] == -1:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack[w] = True
                    call_stack.append((w, 0))
                elif on_stack[w]:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[int] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack[w] = False
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) > len(best_scc):
                        best_scc = comp

    return set(best_scc)


def polyline_length_m(coords: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(len(coords) - 1):
        total += haversine_m(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
    return total


def _bearing_deg(a: tuple[float, float], b: tuple[float, float]) -> float:
    dy = b[0] - a[0]
    dx = (b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) * 0.5))
    return (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0


def _turn_delta_deg(edges, idx_coords, i: int, o: int) -> float:
    """Ângulo da conversão da aresta [i] para [o] em graus (-180..180]; + = direita, - = esquerda."""
    u_i, v_i, *_r, geom_i = edges[i]
    _u_o, v_o, *_r2, geom_o = edges[o]
    node = idx_coords[v_i]
    before = geom_i[-1] if geom_i else idx_coords[u_i]
    after = geom_o[0] if geom_o else idx_coords[v_o]
    d = _bearing_deg(node, after) - _bearing_deg(before, node)
    while d <= -180.0:
        d += 360.0
    while d > 180.0:
        d -= 360.0
    return d


def _pick_by_turn(edges, idx_coords, i: int, candidates: list[int], value: str) -> list[int]:
    """Desambigua quando a via de destino sai do nó nos dois sentidos (via não cortada no nó)."""
    if len(candidates) <= 1:
        return candidates
    deltas = [(_turn_delta_deg(edges, idx_coords, i, o), o) for o in candidates]
    if value.endswith("left_turn"):
        return [min(deltas)[1]]
    if value.endswith("right_turn"):
        return [max(deltas)[1]]
    if value.endswith("straight_on"):
        return [min(deltas, key=lambda t: abs(t[0]))[1]]
    if value.endswith("u_turn"):
        return [max(deltas, key=lambda t: abs(t[0]))[1]]
    return candidates


def split_restricted_nodes(
    edges: list,
    edge_way: list[int],
    idx_coords: list[tuple[float, float]],
    restrictions: dict[int, list[tuple[int, int, str]]],
    barriers: set[int],
    via_way_restrictions: list[tuple[int, list[int], int, str]] | None = None,
) -> tuple[list, dict]:
    """Aplica restrições de conversão e barreiras dividindo nós.

    Para cada nó especial N, calcula as saídas permitidas de cada aresta de entrada; entradas com o
    mesmo conjunto permitido compartilham uma cópia de N (mesma coordenada) que só tem essas saídas
    (arestas de saída duplicadas). As arestas originais de saída de N deixam de existir.

    Barreira: cada entrada só pode voltar pela mesma via (beco sem saída dos dois lados).
    Restrição `from == to` (ex.: `no_u_turn` na mesma via): afeta só a meia-volta.
    Restrições cuja via é uma sequência de ways: ver _apply_via_way_restrictions.
    """
    stats = {
        "restrictions_applied": 0,
        "via_nodes": 0,
        "barrier_nodes": 0,
        "new_nodes": 0,
        "forbidden_transitions": 0,
        "conflicts_ignored": 0,
        "via_way_applied": 0,
        "via_way_unresolved": 0,
        "via_way_redundant": 0,
        "via_way_reasons": defaultdict(int),
        "touched_nodes": set(),
    }
    special = set(restrictions) | set(barriers)
    if not special and not via_way_restrictions:
        return edges, stats

    edges = list(edges)
    edge_way = list(edge_way)
    alive = [True] * len(edges)
    in_map: dict[int, list[int]] = defaultdict(list)
    out_map: dict[int, list[int]] = defaultdict(list)
    for ei, (u, v, *_r) in enumerate(edges):
        if v in special:
            in_map[v].append(ei)
        if u in special:
            out_map[u].append(ei)
    processed: set[int] = set()
    # Id do nó ORIGINAL de cada id (cópias apontam para o nó que foi dividido). Comparar ids de
    # cópia falhava quando dois nós especiais eram vizinhos: a meia-volta da barreira e o
    # `no_u_turn` deixavam de ser reconhecidos (validação Nordeste/Norte: 21 barreiras, 79 retornos).
    orig_node = list(range(len(idx_coords)))

    for node in sorted(special):
        ins = [e for e in in_map[node] if alive[e] and edges[e][1] == node]
        outs = [e for e in out_map[node] if alive[e] and edges[e][0] == node]
        processed.add(node)
        if not ins or not outs:
            continue
        if any(edges[e][0] == node for e in ins):
            continue  # laço u == v: deixa como está

        is_barrier = node in barriers
        node_restr = restrictions.get(node, [])
        allowed_by_in: dict[int, frozenset[int]] = {}
        applied_here = 0
        for i in ins:
            orig_from = orig_node[edges[i][0]]
            way_i = edge_way[i]
            if is_barrier:
                base = {o for o in outs if orig_node[edges[o][1]] == orig_from and edge_way[o] == way_i}
            else:
                base = set(outs)
            forbidden: set[int] = set()
            # Várias `only_*` para a mesma entrada valem como UNIÃO das saídas obrigatórias
            # (interseção zerava as saídas: Av. Presidente Kennedy/PE sumia do grafo).
            mandatory: set[int] = set()
            has_mandatory = False
            applied_i = 0
            for fw, tw, value in node_restr:
                if fw != way_i:
                    continue
                if fw == tw:
                    reverse = {o for o in outs if edge_way[o] == tw and orig_node[edges[o][1]] == orig_from}
                    if value.startswith("no_"):
                        forbidden |= reverse
                    elif value == "only_u_turn":
                        mandatory |= reverse
                        has_mandatory = True
                    else:
                        mandatory |= {o for o in outs if edge_way[o] == tw and o not in reverse}
                        has_mandatory = True
                else:
                    targets = _pick_by_turn(
                        edges, idx_coords, i, [o for o in outs if edge_way[o] == tw], value
                    )
                    if not targets:
                        continue
                    if value.startswith("no_"):
                        forbidden |= set(targets)
                    else:
                        mandatory |= set(targets)
                        has_mandatory = True
                applied_i += 1
            allowed = base - forbidden
            if has_mandatory:
                allowed &= mandatory
            if applied_i and not allowed and base:
                # Restrições contraditórias no OSM deixariam a entrada sem saída e o SCC apagaria
                # a rua: ignora as restrições desta entrada em vez de cortar a malha.
                allowed = set(base)
                stats["conflicts_ignored"] += 1
                applied_i = 0
            applied_here += applied_i
            allowed_by_in[i] = frozenset(allowed)

        all_outs = frozenset(outs)
        if all(a == all_outs for a in allowed_by_in.values()):
            continue

        stats["restrictions_applied"] += applied_here
        if node_restr and applied_here:
            stats["via_nodes"] += 1
        if is_barrier:
            stats["barrier_nodes"] += 1
        stats["forbidden_transitions"] += sum(len(all_outs - a) for a in allowed_by_in.values())

        groups: dict[frozenset[int], list[int]] = defaultdict(list)
        for i, a in allowed_by_in.items():
            groups[a].append(i)

        for o in outs:
            alive[o] = False
        stats["touched_nodes"].add(node)
        first = True
        for allowed, group_ins in groups.items():
            if first:
                copy = node  # a primeira cópia reaproveita o id original
                first = False
            else:
                copy = len(idx_coords)
                idx_coords.append(idx_coords[node])
                orig_node.append(orig_node[node])
                stats["new_nodes"] += 1
            stats["touched_nodes"].add(copy)
            for i in group_ins:
                u, _v, *rest = edges[i]
                edges[i] = (u, copy, *rest)
            for o in sorted(allowed):
                _u, v, *rest = edges[o]
                edges.append((copy, v, *rest))
                edge_way.append(edge_way[o])
                alive.append(True)
                ne = len(edges) - 1
                if v in special and v not in processed:
                    in_map[v].append(ne)

    if via_way_restrictions:
        _apply_via_way_restrictions(edges, edge_way, alive, idx_coords, orig_node, via_way_restrictions, stats)

    result = [e for k, e in enumerate(edges) if alive[k]]
    return result, stats


VIA_WAY_MAX_EDGES = 12
VIA_WAY_MAX_M = 1500


def _apply_via_way_restrictions(edges, edge_way, alive, idx_coords, orig_node, vw_restrictions, stats) -> None:
    """Restrições com `via` = uma ou mais vias (tipicamente retorno proibido entre pistas).

    Para quem chega pela via `from` no nó A, o trecho da via (A -> ... -> B, onde sai a via `to`)
    é duplicado: o carro entra numa cópia exclusiva do trecho, pode sair dele normalmente pelos nós
    intermediários, e no fim (cópia de B) só encontra as saídas permitidas (`no_*`: todas menos a
    via `to`; `only_*`: só a via `to`). Quem chega por outro caminho usa o trecho original.
    """
    relevant: set[int] = set()
    for fw, vias, tw, _v in vw_restrictions:
        relevant.add(fw)
        relevant.update(vias)
        relevant.add(tw)
    way_edges: dict[int, list[int]] = defaultdict(list)
    nodes: set[int] = set()
    for k, e in enumerate(edges):
        if alive[k] and edge_way[k] in relevant:
            way_edges[edge_way[k]].append(k)
            nodes.add(e[0])
            nodes.add(e[1])
    out_idx: dict[int, list[int]] = defaultdict(list)
    for k, e in enumerate(edges):
        if alive[k] and e[0] in nodes:
            out_idx[e[0]].append(k)

    def outs(n: int) -> list[int]:
        return [k for k in out_idx.get(n, ()) if alive[k] and edges[k][0] == n]

    def new_node(like: int) -> int:
        nid = len(idx_coords)
        idx_coords.append(idx_coords[like])
        orig_node.append(orig_node[like])
        stats["new_nodes"] += 1
        stats["touched_nodes"].add(nid)
        return nid

    def add_edge(src: int, u: int, v: int) -> None:
        _u, _v, *rest = edges[src]
        edges.append((u, v, *rest))
        edge_way.append(edge_way[src])
        alive.append(True)
        out_idx[u].append(len(edges) - 1)

    def via_path(a: int, vset: set[int], tw: int) -> list[int] | None:
        """Menor sequência de arestas das vias `via` de A até um nó de onde sai a via `to`."""
        queue = [(a, [], 0)]
        seen = {a}
        while queue:
            nxt = []
            for n, path, dist in queue:
                for k in outs(n):
                    if edge_way[k] not in vset:
                        continue
                    v = edges[k][1]
                    d = dist + edges[k][2]
                    if v in seen or d > VIA_WAY_MAX_M or len(path) >= VIA_WAY_MAX_EDGES:
                        continue
                    seen.add(v)
                    p2 = path + [k]
                    if any(edge_way[o] == tw for o in outs(v)):
                        return p2
                    nxt.append((v, p2, d))
            queue = nxt
        return None

    for fw, vias, tw, value in vw_restrictions:
        vset = set(vias)
        entries: dict[int, list[int]] = defaultdict(list)
        for k in way_edges.get(fw, ()):
            if alive[k]:
                a = edges[k][1]
                if any(edge_way[o] in vset for o in outs(a)):
                    entries[a].append(k)
        if not entries:
            f_arrive = {orig_node[edges[k][1]] for k in way_edges.get(fw, ()) if alive[k]}
            v_leave = {orig_node[edges[k][0]] for v in vset for k in way_edges.get(v, ()) if alive[k]}
            if f_arrive & v_leave:
                # A conversão da via `from` para a `via` já foi proibida no cruzamento (no OSM é comum
                # mapear o "proibido virar" junto com o "proibido retornar"): já está coberta.
                stats["via_way_redundant"] += 1
                continue
            stats["via_way_unresolved"] += 1
            reason = "sem_entrada_via_from" if way_edges.get(fw) else "via_from_fora_do_grafo"
            if not any(way_edges.get(v) for v in vset):
                reason = "via_fora_do_grafo"
            stats["via_way_reasons"][reason] += 1
            continue
        applied = False
        why = "sem_caminho_ate_to"
        if not way_edges.get(tw):
            why = "via_to_fora_do_grafo"
        for a, f_in in entries.items():
            path = via_path(a, vset, tw)
            if not path:
                continue
            chain = [a] + [edges[k][1] for k in path]
            b = chain[-1]
            b_outs = outs(b)
            t_edges = {k for k in b_outs if edge_way[k] == tw}
            allowed_b = [k for k in b_outs if k not in t_edges] if value.startswith("no_") else sorted(t_edges)
            if not allowed_b:
                stats["conflicts_ignored"] += 1
                why = "conflito"
                continue
            copies = [new_node(n) for n in chain]
            for j, n in enumerate(chain[:-1]):
                for k in outs(n):
                    add_edge(k, copies[j], copies[j + 1] if k == path[j] else edges[k][1])
            for k in allowed_b:
                add_edge(k, copies[-1], edges[k][1])
            for k in f_in:
                u, _v, *rest = edges[k]
                edges[k] = (u, copies[0], *rest)
            stats["touched_nodes"].update(chain)
            stats["forbidden_transitions"] += len(b_outs) - len(allowed_b)
            applied = True
        if applied:
            stats["via_way_applied"] += 1
        else:
            stats["via_way_unresolved"] += 1
            stats["via_way_reasons"][why] += 1


def build_dfrg(pbf_path: Path, out_path: Path) -> dict:
    t0 = time.time()
    print(f"Extracting drivable road network from {pbf_path}...")
    ext = RoadExtractor()
    ext.apply_file(str(pbf_path), locations=True, idx="flex_mem")
    print(f"  Parsed {len(ext.ways):,} drivable OSM ways ({len(ext.node_coords):,} road nodes) in {time.time() - t0:.2f}s", flush=True)

    # 1. Identify anchor/junction OSM nodes (degree > 2 or way endpoints or repeated in same way)
    node_use_count: dict[int, int] = defaultdict(int)
    endpoints: set[int] = set()
    # Nós de barreira e nós "via" de restrições também viram âncoras: a via é cortada ali para que
    # o nó exista no grafo e possa ser dividido (ver split_restricted_nodes).
    endpoints.update(ext.barrier_nodes)
    endpoints.update(via for _fw, via, _tw, _v in ext.restrictions)
    for nids, _flags, _speed, _ow, _name, _wid in ext.ways:
        endpoints.add(nids[0])
        endpoints.add(nids[-1])
        seen_in_way: set[int] = set()
        for nid in nids:
            node_use_count[nid] += 1
            if nid in seen_in_way:
                endpoints.add(nid)
            seen_in_way.add(nid)

    def is_anchor(nid: int) -> bool:
        return nid in endpoints or node_use_count[nid] > 1

    # 2. Split ways at anchors -> directed segments with intermediate geometry
    # Store raw directed edges keyed by OSM anchor IDs
    name_to_id: dict[str, int] = {}
    names: list[str] = []

    def get_name_id(name: str) -> int:
        if not name:
            return -1
        nid = name_to_id.get(name)
        if nid is None:
            nid = len(names)
            name_to_id[name] = nid
            names.append(name)
        return nid

    # Directed edges: (u_osm, v_osm, dist_m, time_ds, flags, name_id, geom_coords_excluding_endpoints)
    raw_edges: list[tuple[int, int, int, int, int, int, list[tuple[float, float]]]] = []
    raw_edge_way: list[int] = []  # OSM way id de cada aresta (paralelo a raw_edges)
    node_delay = ext.node_delay_s

    def emit_segment(
        u_osm: int,
        v_osm: int,
        full_coords: list[tuple[float, float]],
        flags: int,
        speed_kmh: float,
        name_id: int,
        way_id: int,
        delay_s: float,
    ) -> None:
        if u_osm == v_osm and len(full_coords) <= 2:
            return
        dist = polyline_length_m(full_coords)
        dist_m = max(1, int(round(dist)))
        time_ds = max(1, int(round((dist / (speed_kmh / 3.6) + delay_s) * 10.0)))
        inter = full_coords[1:-1]
        raw_edges.append((u_osm, v_osm, dist_m, time_ds, flags, name_id, inter))
        raw_edge_way.append(way_id)

    for nids, flags, speed_kmh, oneway_dir, name, way_id in ext.ways:
        name_id = get_name_id(name)
        seg_start = 0
        for i in range(1, len(nids)):
            if i == len(nids) - 1 or is_anchor(nids[i]):
                sub = nids[seg_start : i + 1]
                coords = [ext.node_coords[nid] for nid in sub]
                u_osm, v_osm = sub[0], sub[-1]
                # Semáforo/PARE/lombada contam uma vez por passagem: no sentido u->v valem os nós
                # sub[1:], no sentido v->u os nós sub[:-1].
                delay_fwd = sum(node_delay.get(nid, 0.0) for nid in sub[1:]) if node_delay else 0.0
                delay_bwd = sum(node_delay.get(nid, 0.0) for nid in sub[:-1]) if node_delay else 0.0
                if oneway_dir == 1:
                    emit_segment(u_osm, v_osm, coords, flags, speed_kmh, name_id, way_id, delay_fwd)
                elif oneway_dir == -1:
                    emit_segment(v_osm, u_osm, list(reversed(coords)), flags, speed_kmh, name_id, way_id, delay_bwd)
                else:
                    emit_segment(u_osm, v_osm, coords, flags, speed_kmh, name_id, way_id, delay_fwd)
                    emit_segment(v_osm, u_osm, list(reversed(coords)), flags, speed_kmh, name_id, way_id, delay_bwd)
                seg_start = i

    # 3. Map OSM anchor IDs -> dense integer IDs
    used_osm: set[int] = set()
    for u, v, *_ in raw_edges:
        used_osm.add(u)
        used_osm.add(v)
    osm_to_idx = {oid: i for i, oid in enumerate(sorted(used_osm))}
    idx_coords = [ext.node_coords[oid] for oid in sorted(used_osm)]
    n_pre = len(idx_coords)

    barrier_dense = {osm_to_idx[o] for o in ext.barrier_nodes if o in osm_to_idx}
    restrictions_dense: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    for fw, via, tw, value in ext.restrictions:
        vi = osm_to_idx.get(via)
        if vi is not None:
            restrictions_dense[vi].append((fw, tw, value))
    via_way_restr = list(ext.via_way_restrictions)
    skipped_via_way = ext.skipped_via_way_restrictions

    # Free raw extractor memory
    ext.ways.clear()
    ext.node_coords.clear()
    ext.barrier_nodes.clear()
    ext.restrictions.clear()
    ext.via_way_restrictions.clear()
    ext.node_delay_s.clear()

    # Build temporary directed edges with dense IDs
    dense_edges: list[tuple[int, int, int, int, int, int, list[tuple[float, float]]]] = [
        (osm_to_idx[u], osm_to_idx[v], dm, td, fl, nid, geom)
        for u, v, dm, td, fl, nid, geom in raw_edges
    ]
    raw_edges.clear()

    # 3b. Conversões proibidas (type=restriction) e barreiras viram TOPOLOGIA: cada nó afetado é
    #     dividido em cópias (uma por grupo de arestas de entrada com as mesmas saídas permitidas).
    #     O formato DFRG v1 não muda e qualquer A* por nó passa a respeitar as proibições.
    dense_edges, split_stats = split_restricted_nodes(
        dense_edges, raw_edge_way, idx_coords, restrictions_dense, barrier_dense, via_way_restr
    )
    via_way_restr.clear()
    skipped_via_way += split_stats["via_way_unresolved"]
    if split_stats["via_way_reasons"]:
        print("  Via-way unresolved by reason: " + ", ".join(
            f"{k}={v}" for k, v in sorted(split_stats["via_way_reasons"].items())), flush=True)
    split_stats.pop("via_way_reasons")
    raw_edge_way.clear()
    n_pre = len(idx_coords)
    no_contract: set[int] = split_stats.pop("touched_nodes")
    print(
        f"  Turn restrictions: {split_stats['restrictions_applied']:,} applied at "
        f"{split_stats['via_nodes']:,} junctions ({skipped_via_way:,} via-way skipped) | "
        f"barriers: {split_stats['barrier_nodes']:,} | node copies: +{split_stats['new_nodes']:,} | "
        f"forbidden transitions: {split_stats['forbidden_transitions']:,} | "
        f"conflicts ignored: {split_stats['conflicts_ignored']:,} | "
        f"via-way applied: {split_stats['via_way_applied']:,} | "
        f"via-way already covered: {split_stats['via_way_redundant']:,}",
        flush=True,
    )

    # 4. Second-pass degree-2 contraction across split OSM ways with identical attributes
    # (Skip roundabouts and long edges > 1800m so blacklist avoidance stays spatially sharp)
    # Nós divididos (restrições/barreiras) nunca são contraídos.
    out_map: list[list[int]] = [[] for _ in range(n_pre)]
    in_map: list[list[int]] = [[] for _ in range(n_pre)]
    alive = [True] * len(dense_edges)
    for ei, (u, v, *_rest) in enumerate(dense_edges):
        out_map[u].append(ei)
        in_map[v].append(ei)

    contracted_nodes = 0
    for mid in range(n_pre):
        if mid in no_contract:
            continue
        outs = [e for e in out_map[mid] if alive[e]]
        ins = [e for e in in_map[mid] if alive[e]]

        # Case A: one-way pass-through (1 in, 1 out)
        if len(ins) == 1 and len(outs) == 1:
            e1, e2 = ins[0], outs[0]
            if e1 == e2:
                continue
            u, m1, d1, t1, f1, n1, g1 = dense_edges[e1]
            m2, v, d2, t2, f2, n2, g2 = dense_edges[e2]
            if (
                u != v
                and u != mid
                and v != mid
                and f1 == f2
                and n1 == n2
                and (f1 & FLAG_ROUNDABOUT) == 0
                and (d1 + d2) <= 1800
            ):
                new_ei = len(dense_edges)
                new_geom = g1 + [idx_coords[mid]] + g2
                dense_edges.append((u, v, d1 + d2, t1 + t2, f1, n1, new_geom))
                alive.append(True)
                alive[e1] = False
                alive[e2] = False
                out_map[u].append(new_ei)
                in_map[v].append(new_ei)
                contracted_nodes += 1

        # Case B: bidirectional pass-through (2 in, 2 out, between exactly 2 distinct neighbors a & b)
        elif len(ins) == 2 and len(outs) == 2:
            nbr_in = {dense_edges[e][0] for e in ins}
            nbr_out = {dense_edges[e][1] for e in outs}
            if len(nbr_in) == 2 and nbr_in == nbr_out and mid not in nbr_in:
                a, b = sorted(nbr_in)
                e_am = [e for e in ins if dense_edges[e][0] == a][0]
                e_mb = [e for e in outs if dense_edges[e][1] == b][0]
                e_bm = [e for e in ins if dense_edges[e][0] == b][0]
                e_ma = [e for e in outs if dense_edges[e][1] == a][0]
                _, _, d1, t1, f1, n1, g1 = dense_edges[e_am]
                _, _, d2, t2, f2, n2, g2 = dense_edges[e_mb]
                _, _, d3, t3, f3, n3, g3 = dense_edges[e_bm]
                _, _, d4, t4, f4, n4, g4 = dense_edges[e_ma]
                if (
                    f1 == f2 == f3 == f4
                    and n1 == n2 == n3 == n4
                    and (f1 & FLAG_ROUNDABOUT) == 0
                    and (d1 + d2) <= 1800
                    and (d3 + d4) <= 1800
                ):
                    for old in (e_am, e_mb, e_bm, e_ma):
                        alive[old] = False
                    ei_ab = len(dense_edges)
                    dense_edges.append((a, b, d1 + d2, t1 + t2, f1, n1, g1 + [idx_coords[mid]] + g2))
                    alive.append(True)
                    out_map[a].append(ei_ab)
                    in_map[b].append(ei_ab)

                    ei_ba = len(dense_edges)
                    dense_edges.append((b, a, d3 + d4, t3 + t4, f3, n3, g3 + [idx_coords[mid]] + g4))
                    alive.append(True)
                    out_map[b].append(ei_ba)
                    in_map[a].append(ei_ba)
                    contracted_nodes += 1

    active_edges = [dense_edges[i] for i, ok in enumerate(alive) if ok]
    print(f"  Pre-SCC: {n_pre:,} anchors, contracted {contracted_nodes:,} split-way nodes -> {len(active_edges):,} directed edges")

    # 5. Compute largest Strongly Connected Component (eliminates unreachable islands & dead traps)
    adj: list[list[int]] = [[] for _ in range(n_pre)]
    for u, v, *_ in active_edges:
        adj[u].append(v)

    scc_nodes = largest_scc(n_pre, adj)
    scc_edges = [e for e in active_edges if e[0] in scc_nodes and e[1] in scc_nodes]

    # Compact final node IDs 0..nodeCount-1
    final_old_nodes = sorted(scc_nodes)
    old_to_new = {old: new for new, old in enumerate(final_old_nodes)}
    node_count = len(final_old_nodes)

    node_lat_e6 = [int(round(idx_coords[o][0] * 1_000_000)) for o in final_old_nodes]
    node_lng_e6 = [int(round(idx_coords[o][1] * 1_000_000)) for o in final_old_nodes]

    # Remap names to only those referenced by surviving SCC edges
    used_name_ids = sorted({e[5] for e in scc_edges if e[5] >= 0})
    old_name_to_new = {old: new for new, old in enumerate(used_name_ids)}
    final_names = [names[old] for old in used_name_ids]

    # Group edges by new fromNode (CSR order)
    by_from: list[list[tuple[int, int, int, int, int, list[tuple[float, float]]]]] = [
        [] for _ in range(node_count)
    ]
    for u, v, dm, td, fl, nid, geom in scc_edges:
        nu = old_to_new[u]
        nv = old_to_new[v]
        nnid = old_name_to_new[nid] if nid >= 0 else -1
        by_from[nu].append((nv, dm, td, fl, nnid, geom))

    first_edge: list[int] = [0] * (node_count + 1)
    edge_to: list[int] = []
    edge_dist_m: list[int] = []
    edge_time_ds: list[int] = []
    edge_flags: list[int] = []
    edge_name_id: list[int] = []
    edge_geom_offset: list[int] = [0]
    geom_lat_e6: list[int] = []
    geom_lng_e6: list[int] = []

    for u in range(node_count):
        edges_u = by_from[u]
        # Deterministic ordering by destination node
        edges_u.sort(key=lambda x: (x[0], x[2]))
        first_edge[u] = len(edge_to)
        for nv, dm, td, fl, nnid, geom in edges_u:
            edge_to.append(nv)
            edge_dist_m.append(dm)
            edge_time_ds.append(td)
            edge_flags.append(fl)
            edge_name_id.append(nnid)
            for glat, glng in geom:
                geom_lat_e6.append(int(round(glat * 1_000_000)))
                geom_lng_e6.append(int(round(glng * 1_000_000)))
            edge_geom_offset.append(len(geom_lat_e6))
    first_edge[node_count] = len(edge_to)

    edge_count = len(edge_to)
    name_count = len(final_names)
    geom_count = len(geom_lat_e6)

    bbox_min_lat = min(node_lat_e6)
    bbox_max_lat = max(node_lat_e6)
    bbox_min_lng = min(node_lng_e6)
    bbox_max_lng = max(node_lng_e6)

    # 6. Serialize DFRG v1 binary file (strict little-endian)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        # 48-byte Header
        header = struct.pack(
            "<4sHHiiiiiiii8s",
            b"DFRG",
            1,
            0,
            node_count,
            edge_count,
            name_count,
            geom_count,
            bbox_min_lat,
            bbox_min_lng,
            bbox_max_lat,
            bbox_max_lng,
            b"\x00" * 8,
        )
        assert len(header) == 48
        f.write(header)

        # Nodes
        f.write(struct.pack(f"<{node_count}i", *node_lat_e6))
        f.write(struct.pack(f"<{node_count}i", *node_lng_e6))
        f.write(struct.pack(f"<{node_count + 1}i", *first_edge))

        # Directed Edges
        f.write(struct.pack(f"<{edge_count}i", *edge_to))
        f.write(struct.pack(f"<{edge_count}i", *edge_dist_m))
        f.write(struct.pack(f"<{edge_count}i", *edge_time_ds))
        f.write(struct.pack(f"<{edge_count}H", *edge_flags))
        f.write(struct.pack(f"<{edge_count}i", *edge_name_id))
        f.write(struct.pack(f"<{edge_count + 1}i", *edge_geom_offset))

        # Intermediate Edge Geometry
        if geom_count > 0:
            f.write(struct.pack(f"<{geom_count}i", *geom_lat_e6))
            f.write(struct.pack(f"<{geom_count}i", *geom_lng_e6))

        # Street Name Table
        for s in final_names:
            b = s.encode("utf-8")
            if len(b) > 65535:
                b = b[:65535]
            f.write(struct.pack("<H", len(b)))
            f.write(b)

    size_bytes = out_path.stat().st_size
    est_heap_mb = (node_count * 20 + edge_count * 28 + geom_count * 8) / (1024 * 1024)
    print(
        f"Wrote {out_path} ({size_bytes / (1024 * 1024):.2f} MB, {size_bytes:,} bytes) in {time.time() - t0:.2f}s\n"
        f"  Nodes: {node_count:,} | Directed Edges: {edge_count:,} | "
        f"Geom Pts: {geom_count:,} | Street Names: {name_count:,} | Est. Android heap: ~{est_heap_mb:.1f} MB",
        flush=True,
    )

    return {
        "nodes": node_count,
        "edges": edge_count,
        "geom_points": geom_count,
        "names": name_count,
        "size_bytes": size_bytes,
        "bbox": [
            bbox_min_lng / 1e6,
            bbox_min_lat / 1e6,
            bbox_max_lng / 1e6,
            bbox_max_lat / 1e6,
        ],
    }


def verify_and_test_route(dfrg_path: Path, region_id: str = "joinville") -> None:
    """Re-parse DFRG v1 strictly from disk and run Joinville A* sanity routes."""
    data = dfrg_path.read_bytes()
    off = 0
    magic, ver, flags, n_cnt, e_cnt, name_cnt, g_cnt, min_lat, min_lng, max_lat, max_lng, res = (
        struct.unpack_from("<4sHHiiiiiiii8s", data, off)
    )
    off += 48
    assert magic == b"DFRG" and ver == 1 and flags == 0 and res == b"\x00" * 8

    node_lat = struct.unpack_from(f"<{n_cnt}i", data, off); off += 4 * n_cnt
    node_lng = struct.unpack_from(f"<{n_cnt}i", data, off); off += 4 * n_cnt
    first_edge = struct.unpack_from(f"<{n_cnt + 1}i", data, off); off += 4 * (n_cnt + 1)
    edge_to = struct.unpack_from(f"<{e_cnt}i", data, off); off += 4 * e_cnt
    edge_dist = struct.unpack_from(f"<{e_cnt}i", data, off); off += 4 * e_cnt
    edge_time = struct.unpack_from(f"<{e_cnt}i", data, off); off += 4 * e_cnt
    edge_flags = struct.unpack_from(f"<{e_cnt}H", data, off); off += 2 * e_cnt
    edge_name = struct.unpack_from(f"<{e_cnt}i", data, off); off += 4 * e_cnt
    edge_geom_off = struct.unpack_from(f"<{e_cnt + 1}i", data, off); off += 4 * (e_cnt + 1)
    geom_lat = struct.unpack_from(f"<{g_cnt}i", data, off); off += 4 * g_cnt
    geom_lng = struct.unpack_from(f"<{g_cnt}i", data, off); off += 4 * g_cnt

    names: list[str] = []
    for _ in range(name_cnt):
        (blen,) = struct.unpack_from("<H", data, off); off += 2
        names.append(data[off : off + blen].decode("utf-8"))
        off += blen

    assert off == len(data), f"Trailing bytes: parsed {off} vs file {len(data)}"
    assert first_edge[0] == 0 and first_edge[n_cnt] == e_cnt
    assert edge_geom_off[0] == 0 and edge_geom_off[e_cnt] == g_cnt

    # Count flags for sanity diagnostics
    n_oneway = sum(1 for fl in edge_flags if fl & FLAG_ONEWAY)
    n_roundabout = sum(1 for fl in edge_flags if fl & FLAG_ROUNDABOUT)
    n_toll = sum(1 for fl in edge_flags if fl & FLAG_TOLL)
    n_unpaved = sum(1 for fl in edge_flags if fl & FLAG_UNPAVED)
    print(
        f"Binary integrity OK ({len(data):,} bytes exact) | "
        f"oneway={n_oneway:,}, roundabout={n_roundabout:,}, toll={n_toll:,}, unpaved={n_unpaved:,}"
    )

    def nearest_node(lat: float, lng: float) -> tuple[int, float]:
        tlat, tlng = int(lat * 1e6), int(lng * 1e6)
        best_i, best_d2 = -1, 10**30
        for i in range(n_cnt):
            dl = node_lat[i] - tlat
            dg = node_lng[i] - tlng
            d2 = dl * dl + dg * dg
            if d2 < best_d2:
                best_d2, best_i = d2, i
        dist_m = haversine_m(lat, lng, node_lat[best_i] / 1e6, node_lng[best_i] / 1e6)
        return best_i, dist_m

    def run_astar(src: int, dst: int) -> tuple[float, float, list[str], int, float]:
        t0 = time.perf_counter()
        dlat, dlng = node_lat[dst] / 1e6, node_lng[dst] / 1e6
        max_mps = 110.0 / 3.6  # admissible heuristic speed
        g_score = [10**15] * n_cnt
        parent_node = [-1] * n_cnt
        parent_edge = [-1] * n_cnt
        g_score[src] = 0
        pq: list[tuple[float, int]] = [(0.0, src)]
        settled = 0

        while pq:
            _f, u = heapq.heappop(pq)
            settled += 1
            if u == dst:
                break
            gu = g_score[u]
            for ei in range(first_edge[u], first_edge[u + 1]):
                v = edge_to[ei]
                ng = gu + edge_time[ei]
                if ng < g_score[v]:
                    g_score[v] = ng
                    parent_node[v] = u
                    parent_edge[v] = ei
                    h = (haversine_m(node_lat[v] / 1e6, node_lng[v] / 1e6, dlat, dlng) / max_mps) * 10.0
                    heapq.heappush(pq, (ng + h, v))

        ms = (time.perf_counter() - t0) * 1000.0
        assert parent_node[dst] != -1, "Route not found!"
        path_edges: list[int] = []
        cur = dst
        while cur != src:
            path_edges.append(parent_edge[cur])
            cur = parent_node[cur]
        path_edges.reverse()

        total_m = sum(edge_dist[e] for e in path_edges)
        total_ds = sum(edge_time[e] for e in path_edges)
        streets: list[str] = []
        for e in path_edges:
            nid = edge_name[e]
            sn = names[nid] if nid >= 0 else ""
            if sn and (not streets or streets[-1] != sn):
                streets.append(sn)
        return total_m / 1000.0, total_ds / 600.0, streets, settled, ms

    if region_id == "joinville":
        tests = [
            ("Terminal Central -> Aeroporto de Joinville", (-26.3046, -48.8461), (-26.2244, -48.7974)),
            ("Terminal Central -> Shopping Garten", (-26.3046, -48.8461), (-26.2544, -48.8535)),
            ("Iririú -> Araquari Centro", (-26.2712, -48.8172), (-26.3703, -48.7219)),
        ]
    elif region_id == "pa":
        tests = [
            ("Belém Ver-o-Peso -> Aeroporto Val-de-Cans", (-1.4525, -48.5037), (-1.3847, -48.4787)),
            ("Belém Nazaré -> Ananindeua Centro", (-1.4530, -48.4810), (-1.3656, -48.3722)),
        ]
    else:
        # Generic connectivity test between two graph nodes
        s0, d0 = 0, min(n_cnt - 1, max(1, n_cnt // 3))
        km, mins, streets, settled, ms = run_astar(s0, d0)
        print(f"Generic SCC A* check (node {s0}->{d0}): {km:.2f} km, {mins:.1f} min ({ms:.1f} ms)")
        return

    print(f"\n--- {region_id.upper()} DFRG v1 Sanity Routes (Python A*) ---")
    for label, p_from, p_to in tests:
        s, sd = nearest_node(*p_from)
        d, dd = nearest_node(*p_to)
        km, mins, streets, settled, ms = run_astar(s, d)
        preview = " -> ".join(streets[:6]) + (" -> ..." if len(streets) > 6 else "")
        print(
            f"  {label}: {km:.2f} km, {mins:.1f} min "
            f"(snap {sd:.0f}m/{dd:.0f}m, settled={settled:,}, {ms:.1f} ms)\n"
            f"    Via: {preview}"
        )


def main() -> int:
    import argparse

    root = Path(__file__).parent
    ap = argparse.ArgumentParser(description="Build DFRG v1 binary routing graph from OSM PBF.")
    ap.add_argument("--region", default="joinville")
    ap.add_argument("--pbf", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--no-test", action="store_true")
    args, unknown = ap.parse_known_args()

    pbf = args.pbf or (Path(unknown[0]) if len(unknown) > 0 else root / "out" / f"{args.region}.osm.pbf")
    out = args.out or (Path(unknown[1]) if len(unknown) > 1 else root / "out" / "routing" / "routing.dfrg")
    if not pbf.exists():
        print(f"ERROR: OSM PBF not found: {pbf}", file=sys.stderr)
        return 1
    build_dfrg(pbf, out)
    if not args.no_test:
        verify_and_test_route(out, args.region)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

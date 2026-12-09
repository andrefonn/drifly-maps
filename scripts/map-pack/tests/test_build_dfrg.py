"""Testes do gerador DFRG com um mapa OSM sintético (sem rede, sem pacote real).

Rodar: python -m unittest discover -s scripts/map-pack/tests -v
"""
from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_dfrg  # noqa: E402

# Cruzamento central C com 4 braços (N, S, E, W), quarteirões fechando a malha pelo norte,
# uma rua com balizador (bollard) e um semáforo no meio da Rua Leste.
NODES = {
    1: (-26.3000, -48.8500, {}),  # C
    2: (-26.2980, -48.8500, {}),  # N
    3: (-26.3020, -48.8500, {}),  # S
    4: (-26.3000, -48.8478, {}),  # E
    5: (-26.3000, -48.8522, {}),  # W
    6: (-26.2980, -48.8478, {}),  # NE
    7: (-26.2980, -48.8522, {}),  # NW
    8: (-26.3000, -48.8467, {"barrier": "bollard"}),  # B
    9: (-26.3000, -48.8456, {}),  # E2
    10: (-26.2980, -48.8456, {}),  # NE2
    11: (-26.3000, -48.8489, {"highway": "traffic_signals"}),  # semáforo
    12: (-26.3040, -48.8500, {}),  # S2
    13: (-26.3040, -48.8478, {}),  # SE
}

WAYS = {
    101: ([3, 1], "Rua Sul"),
    102: ([1, 2], "Rua Norte"),
    103: ([1, 11, 4], "Rua Leste"),
    104: ([1, 5], "Rua Oeste"),
    105: ([7, 2, 6, 10], "Rua Topo"),
    106: ([4, 6], "Rua Lado Leste"),
    107: ([5, 7], "Rua Lado Oeste"),
    108: ([4, 8, 9], "Rua Bloqueada"),
    109: ([9, 10], "Rua Fundo"),
    110: ([12, 3], "Rua Sul Baixa"),
    111: ([12, 13, 4], "Rua Baixa"),
}

RELATIONS = [
    # Vindo do Sul (rumo Norte), proibido virar à esquerda (Oeste).
    (201, "no_left_turn", 101, 1, 104, {}),
    # Vindo do Oeste, somente seguir em frente (Leste).
    (202, "only_straight_on", 104, 1, 103, {}),
    # Exceção para carros: deve ser ignorada.
    (203, "no_right_turn", 102, 1, 104, {"except": "motorcar"}),
    # Segunda obrigatória na mesma entrada (Oeste): vale a UNIÃO com a 202 (em frente OU direita).
    (204, "only_right_turn", 104, 1, 101, {}),
]


def _tag_xml(tags: dict) -> str:
    return "".join(f'<tag k="{k}" v="{v}"/>' for k, v in tags.items())


def write_osm(path: Path, nodes=None, ways=None, relations=None) -> None:
    nodes = NODES if nodes is None else nodes
    ways = WAYS if ways is None else ways
    relations = RELATIONS if relations is None else relations
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6" generator="test">']
    for nid, (lat, lng, tags) in nodes.items():
        parts.append(f'<node id="{nid}" version="1" lat="{lat}" lon="{lng}">{_tag_xml(tags)}</node>')
    for wid, spec in ways.items():
        nds, name = spec[0], spec[1]
        extra_tags = spec[2] if len(spec) > 2 else {}
        refs = "".join(f'<nd ref="{n}"/>' for n in nds)
        parts.append(
            f'<way id="{wid}" version="1">{refs}'
            f'{_tag_xml({"highway": "residential", "name": name, **extra_tags})}</way>'
        )
    for rid, value, fw, via, tw, extra in relations:
        if isinstance(via, tuple):  # ("w", id1, id2, ...) = via por vias
            via_xml = "".join(f'<member type="way" ref="{w}" role="via"/>' for w in via[1:])
        else:
            via_xml = f'<member type="node" ref="{via}" role="via"/>'
        members = (
            f'<member type="way" ref="{fw}" role="from"/>'
            f'{via_xml}'
            f'<member type="way" ref="{tw}" role="to"/>'
        )
        tags = {"type": "restriction", "restriction": value, **extra}
        parts.append(f'<relation id="{rid}" version="1">{members}{_tag_xml(tags)}</relation>')
    parts.append("</osm>")
    path.write_text("\n".join(parts), encoding="utf-8")


def parse_dfrg(path: Path) -> dict:
    data = path.read_bytes()
    off = 0
    magic, ver, _fl, n, e, nm, g, *_bbox, _res = struct.unpack_from("<4sHHiiiiiiii8s", data, off)
    assert magic == b"DFRG" and ver == 1
    off += 48

    def ints(count: int, fmt: str = "i") -> tuple:
        nonlocal off
        vals = struct.unpack_from(f"<{count}{fmt}", data, off)
        off += struct.calcsize(fmt) * count
        return vals

    lat = ints(n)
    lng = ints(n)
    first = ints(n + 1)
    to = ints(e)
    dist = ints(e)
    time_ds = ints(e)
    ints(e, "H")
    name_id = ints(e)
    ints(e + 1)
    ints(g)
    ints(g)
    names = []
    for _ in range(nm):
        (blen,) = struct.unpack_from("<H", data, off)
        off += 2
        names.append(data[off : off + blen].decode("utf-8"))
        off += blen
    edges = []
    for u in range(n):
        for k in range(first[u], first[u + 1]):
            edges.append((u, to[k], dist[k], time_ds[k], names[name_id[k]] if name_id[k] >= 0 else ""))
    return {"lat": lat, "lng": lng, "edges": edges, "n": n}


class BuildDfrgSyntheticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        osm = tmp / "synthetic.osm"
        write_osm(osm)
        out = tmp / "routing.dfrg"
        build_dfrg.build_dfrg(osm, out)
        cls.g = parse_dfrg(out)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def nodes_at(self, osm_id: int) -> set[int]:
        lat, lng, _ = NODES[osm_id]
        la, lo = int(round(lat * 1e6)), int(round(lng * 1e6))
        return {i for i in range(self.g["n"]) if self.g["lat"][i] == la and self.g["lng"][i] == lo}

    def transitions_at(self, via_osm: int) -> set[tuple[int, int]]:
        """Pares (osm de origem, osm de destino) possíveis passando pelo nó [via_osm]."""
        coord_to_osm = {}
        for oid in NODES:
            for i in self.nodes_at(oid):
                coord_to_osm[i] = oid
        vias = self.nodes_at(via_osm)
        out = set()
        for (u, v, *_r) in self.g["edges"]:
            if v not in vias:
                continue
            for (u2, v2, *_r2) in self.g["edges"]:
                if u2 == v:
                    out.add((coord_to_osm.get(u), coord_to_osm.get(v2)))
        return out

    def test_no_left_turn_is_removed_and_other_turns_kept(self) -> None:
        t = self.transitions_at(1)
        self.assertNotIn((3, 5), t, "Sul -> Oeste (proibido virar à esquerda) não pode existir")
        self.assertIn((3, 2), t)
        self.assertIn((4, 5), t, "Leste -> Oeste (em frente) continua permitido")

    def test_multiple_only_restrictions_are_united(self) -> None:
        t = self.transitions_at(1)
        from_west = {dst for src, dst in t if src == 5}
        # only_straight_on (Leste, osm 4) + only_right_turn (Sul, osm 3) na mesma entrada:
        # as duas saídas valem; Norte e a meia-volta ficam proibidos. (Antes a interseção zerava.)
        self.assertEqual({4, 3}, from_west)

    def test_except_motorcar_restriction_is_ignored(self) -> None:
        t = self.transitions_at(1)
        self.assertIn((2, 5), t, "Restrição com except=motorcar não vale para carro")

    def test_junction_was_split_into_copies(self) -> None:
        self.assertGreaterEqual(len(self.nodes_at(1)), 2)

    def test_bollard_blocks_passage(self) -> None:
        t = self.transitions_at(8)
        self.assertTrue(t, "o balizador continua como fim de rua dos dois lados")
        for src, dst in t:
            self.assertEqual(src, dst, f"passagem pelo balizador {src} -> {dst} não pode existir")

    def test_traffic_signal_adds_delay_to_edge_time(self) -> None:
        c = self.nodes_at(1)
        e = self.nodes_at(4)
        w = self.nodes_at(5)
        east = [ed for ed in self.g["edges"] if ed[0] in c and ed[1] in e]
        west = [ed for ed in self.g["edges"] if ed[0] in c and ed[1] in w]
        self.assertTrue(east and west)
        ce, cw = east[0], west[0]
        expected_east_no_signal = cw[3] * ce[2] / cw[2]
        delay_ds = ce[3] - expected_east_no_signal
        self.assertAlmostEqual(build_dfrg.DELAY_TRAFFIC_SIGNALS_S * 10, delay_ds, delta=6)


# Balizador (B) vizinho de um cruzamento (J) que é dividido por restrição: a meia-volta no
# balizador precisa continuar existindo para as entradas vindas de TODAS as cópias de J.
ADJ_NODES = {
    1: (-26.4000, -48.8500, {}),  # J
    2: (-26.4020, -48.8500, {}),  # S
    3: (-26.3980, -48.8500, {}),  # N
    4: (-26.4000, -48.8522, {}),  # W
    5: (-26.4000, -48.8489, {"barrier": "bollard"}),  # B
    6: (-26.4000, -48.8478, {}),  # F
    7: (-26.3980, -48.8478, {}),  # NF
    8: (-26.3980, -48.8522, {}),  # NW
}
ADJ_WAYS = {
    301: ([2, 1], "Sul"),
    302: ([1, 3], "Norte"),
    303: ([1, 4], "Oeste"),
    304: ([1, 5, 6], "Leste com balizador"),
    305: ([8, 3, 7], "Topo"),
    306: ([6, 7], "Lado Leste"),
    307: ([4, 8], "Lado Oeste"),
}
ADJ_RELATIONS = [(401, "no_left_turn", 301, 1, 303, {})]


class AdjacentSpecialNodesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        osm = tmp / "adjacent.osm"
        write_osm(osm, ADJ_NODES, ADJ_WAYS, ADJ_RELATIONS)
        out = tmp / "routing.dfrg"
        build_dfrg.build_dfrg(osm, out)
        cls.g = parse_dfrg(out)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def at(self, osm_id: int) -> set[int]:
        lat, lng, _ = ADJ_NODES[osm_id]
        la, lo = int(round(lat * 1e6)), int(round(lng * 1e6))
        return {i for i in range(self.g["n"]) if self.g["lat"][i] == la and self.g["lng"][i] == lo}

    def test_junction_is_split(self) -> None:
        self.assertGreaterEqual(len(self.at(1)), 2)

    def test_bollard_keeps_u_turn_for_every_junction_copy(self) -> None:
        j, b = self.at(1), self.at(5)
        into_b = [(u, v) for (u, v, *_r) in self.g["edges"] if u in j and v in b]
        # Cada cópia de J (S-entrada e demais) tem a sua aresta para o balizador; antes, a meia-volta
        # de uma delas não era reconhecida, a entrada virava beco sem saída e o SCC a apagava.
        self.assertEqual(len(j), len(into_b))
        for _u, v in into_b:
            outs = {w for (u2, w, *_r) in self.g["edges"] if u2 == v}
            self.assertTrue(outs & j, "no balizador, quem veio de J precisa poder voltar para J")
            self.assertFalse(outs & self.at(6), "passar pelo balizador continua proibido")


# Avenida de pista dupla: pista Leste (11->12->13), pista Oeste (23->22->21) e o retorno
# 12->22. Proibido retornar da pista Leste para a Oeste PELO retorno (via = way 503); sair do
# retorno para a rua lateral 504 continua permitido, e quem vem pela pista Oeste segue normal.
VW_NODES = {
    11: (-26.5000, -48.8600, {}),
    12: (-26.5000, -48.8500, {}),
    13: (-26.5000, -48.8400, {}),
    21: (-26.4995, -48.8600, {}),
    22: (-26.4995, -48.8500, {}),
    23: (-26.4995, -48.8400, {}),
    30: (-26.4980, -48.8500, {}),
    31: (-26.4980, -48.8400, {}),
}
ONE = {"oneway": "yes"}
VW_WAYS = {
    501: ([11, 12, 13], "Pista Leste", ONE),
    502: ([23, 22, 21], "Pista Oeste", ONE),
    503: ([12, 22], "Retorno", ONE),
    504: ([22, 30], "Rua Lateral"),
    505: ([13, 23], "Ligação Leste"),
    506: ([21, 11], "Ligação Oeste"),
    507: ([30, 31, 23], "Rua de Cima"),
}
VW_RELATIONS = [(601, "no_u_turn", 501, ("w", 503), 502, {})]


class ViaWayRestrictionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        osm = tmp / "viaway.osm"
        write_osm(osm, VW_NODES, VW_WAYS, VW_RELATIONS)
        out = tmp / "routing.dfrg"
        build_dfrg.build_dfrg(osm, out)
        cls.g = parse_dfrg(out)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def at(self, osm_id: int) -> set[int]:
        lat, lng, _ = VW_NODES[osm_id]
        la, lo = int(round(lat * 1e6)), int(round(lng * 1e6))
        return {i for i in range(self.g["n"]) if self.g["lat"][i] == la and self.g["lng"][i] == lo}

    def out_targets(self, nodes: set[int]) -> set[int]:
        return {v for (u, v, *_r) in self.g["edges"] if u in nodes}

    def test_from_east_lane_retorno_cannot_reach_west_lane(self) -> None:
        # Nós de 12 alcançados direto da pista Leste (vindo de 11).
        a_from_east = {v for (u, v, *_r) in self.g["edges"] if u in self.at(11) and v in self.at(12)}
        self.assertTrue(a_from_east)
        b_reached = self.out_targets(a_from_east) & self.at(22)
        self.assertTrue(b_reached, "o retorno continua existindo para quem vem da pista Leste")
        after_b = self.out_targets(b_reached)
        self.assertFalse(after_b & self.at(21), "proibido seguir para a pista Oeste pelo retorno")
        self.assertTrue(after_b & self.at(30), "sair do retorno para a rua lateral continua permitido")

    def test_west_lane_traffic_is_untouched(self) -> None:
        # Quem já está na pista Oeste (vindo de 23) passa por 22 e segue para 21 normalmente.
        b_from_west = {v for (u, v, *_r) in self.g["edges"] if u in self.at(23) and v in self.at(22)}
        self.assertTrue(b_from_west)
        self.assertTrue(self.out_targets(b_from_west) & self.at(21))

    def test_restriction_was_counted_as_applied(self) -> None:
        self.assertGreaterEqual(len(self.at(22)), 2, "o fim do retorno ganhou uma cópia exclusiva")


class DrivableRulesTest(unittest.TestCase):
    def test_access_hierarchy(self) -> None:
        self.assertFalse(build_dfrg.is_drivable({"highway": "residential", "access": "no"}))
        self.assertTrue(build_dfrg.is_drivable({"highway": "residential", "access": "no", "motor_vehicle": "yes"}))
        self.assertFalse(build_dfrg.is_drivable({"highway": "residential", "motor_vehicle": "yes", "motorcar": "no"}))
        self.assertFalse(build_dfrg.is_drivable({"highway": "primary", "motor_vehicle": "psv"}))
        self.assertFalse(build_dfrg.is_drivable({"highway": "residential", "access": "delivery"}))
        self.assertTrue(build_dfrg.is_drivable({"highway": "residential", "access": "destination"}))

    def test_service_and_track_filters(self) -> None:
        self.assertFalse(build_dfrg.is_drivable({"highway": "service", "service": "parking"}))
        self.assertTrue(build_dfrg.is_drivable({"highway": "service"}))
        self.assertFalse(build_dfrg.is_drivable({"highway": "track", "tracktype": "grade4"}))

    def test_oneway_motor_vehicle_wins(self) -> None:
        self.assertEqual("no", build_dfrg.oneway_tag({"oneway": "yes", "oneway:motor_vehicle": "no"}))
        self.assertEqual("yes", build_dfrg.oneway_tag({"oneway:vehicle": "yes"}))

    def test_maxspeed_is_monotonic_with_defaults(self) -> None:
        primary_50 = build_dfrg.parse_maxspeed_kmh({"maxspeed": "50"}, 60.0, 2)
        tertiary_default = build_dfrg.parse_maxspeed_kmh({}, 45.0, 4)
        residential_default = build_dfrg.parse_maxspeed_kmh({}, 35.0, 5)
        self.assertGreater(primary_50, tertiary_default)
        self.assertGreater(tertiary_default, residential_default)

    def test_barrier_rules(self) -> None:
        self.assertTrue(build_dfrg.node_blocks_motor_traffic({"barrier": "bollard"}))
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "lift_gate", "motor_vehicle": "yes"}))
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "cattle_grid"}))
        # Portão sem tag de acesso passa; com acesso privado bloqueia.
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "gate"}))
        self.assertTrue(build_dfrg.node_blocks_motor_traffic({"barrier": "gate", "access": "private"}))
        self.assertTrue(build_dfrg.node_blocks_motor_traffic({"barrier": "lift_gate", "motor_vehicle": "no"}))
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "bollard", "motor_vehicle": "yes"}))
        # Meio-fio: só o alto explícito ou com acesso restrito bloqueia.
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "kerb"}))
        self.assertFalse(build_dfrg.node_blocks_motor_traffic({"barrier": "kerb", "kerb": "rolled"}))
        self.assertTrue(build_dfrg.node_blocks_motor_traffic({"barrier": "kerb", "kerb": "raised"}))
        self.assertTrue(build_dfrg.node_blocks_motor_traffic({"barrier": "kerb", "access": "no"}))


if __name__ == "__main__":
    unittest.main()

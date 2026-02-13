import os
import json
import math
from neo4j import GraphDatabase
import osmnx as ox


class RoadNetworkEngine:
    def __init__(self):
        self.uri = "bolt://localhost:7687"
        self.auth = ("neo4j", "Owiwier2026")
        self.db_name = "torun2"

        self.driver = GraphDatabase.driver(self.uri, auth=self.auth)
        self.GRAPH_NAME = "torun-graph"
        self.fp_bounds_file = "torun_boundary.geojson"
        self.city_boundary_geojson = None

    def close(self):
        self.driver.close()

    #zamienia wartości NaN/Infinity na None, które są bezpieczne dla JSON.
    def _recursive_clean(self, obj):
        if isinstance(obj, float):
            if math.isnan(obj) or math.isinf(obj):
                return None
            return obj
        elif isinstance(obj, dict):
            return {k: self._recursive_clean(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._recursive_clean(v) for v in obj]
        return obj


    def load_data(self):
        if not os.path.exists(self.fp_bounds_file):
            print("INFO: Pobieranie granic administracyjnych...")
            try:
                gdf = ox.geocode_to_gdf("Toruń, Poland")
                gdf.to_file(self.fp_bounds_file, driver="GeoJSON")
            except Exception as e:
                print(f"WARN: Nie udało się pobrać granic: {e}")

        if os.path.exists(self.fp_bounds_file):
            with open(self.fp_bounds_file, 'r', encoding='utf-8') as f:
                self.city_boundary_geojson = json.load(f)

        #inicjalizacja gds
        print(f"INFO: Łączenie z bazą '{self.db_name}'...")
        try:
            with self.driver.session(database=self.db_name) as session:
                count = session.run("MATCH (n:Intersection) RETURN count(n) as c").single()['c']

                if count == 0:
                    print(f"!!! BŁĄD: Baza '{self.db_name}' jest pusta. Uruchom 'importer.py' !!!")
                    return

                #reset i tworzenie projekcji
                session.run(f"CALL gds.graph.drop('{self.GRAPH_NAME}', false)")
                session.run(f"""
                    CALL gds.graph.project(
                        '{self.GRAPH_NAME}',
                        'Intersection',
                        'ROAD',
                        {{
                            relationshipProperties: ['length', 'travel_time']
                        }}
                    )
                """)
                print("INFO: Projekcja GDS gotowa.")
        except Exception as e:
            print(f"ERROR: Błąd Neo4j: {e}")

    def get_city_boundary(self):
        if self.city_boundary_geojson:
            return json.dumps(self.city_boundary_geojson)
        return None

    def _find_nearest_node(self, tx, lat, lng):
        query = """
        MATCH (n:Intersection)
        WITH n, point.distance(n.location, point({latitude: $lat, longitude: $lng})) AS dist
        ORDER BY dist ASC
        LIMIT 1
        RETURN n.osmid AS id
        """
        res = tx.run(query, lat=lat, lng=lng).single()
        return res['id'] if res else None

    def get_shortest_path(self, start_lat, start_lng, end_lat, end_lng, mode='fastest'):
        weight_prop = 'travel_time' if mode == 'fastest' else 'length'

        with self.driver.session(database=self.db_name) as session:
            start_id = session.execute_read(self._find_nearest_node, start_lat, start_lng)
            end_id = session.execute_read(self._find_nearest_node, end_lat, end_lng)

            if not start_id or not end_id:
                return None

            try:
                result = session.run(f"""
                    MATCH (source:Intersection {{osmid: $start_id}}), (target:Intersection {{osmid: $end_id}})
                    CALL gds.shortestPath.dijkstra.stream('{self.GRAPH_NAME}', {{
                        sourceNode: source,
                        targetNode: target,
                        relationshipWeightProperty: $weight
                    }})
                    YIELD nodeIds
                    RETURN nodeIds
                """, start_id=start_id, end_id=end_id, weight=weight_prop).single()
            except Exception as e:
                print(f"ERROR GDS: {e}")
                return None

            if not result: return None
            node_ids = result['nodeIds']

            query_geom = """
            UNWIND range(0, size($ids)-2) AS i
            MATCH (u:Intersection)-[r:ROAD]-(v:Intersection)
            WHERE id(u) = $ids[i] AND id(v) = $ids[i+1]
            RETURN r.geometry AS geom, u.lat AS u_lat, u.lng AS u_lng, v.lat AS v_lat, v.lng AS v_lng
            LIMIT 10000
            """

            res_geom = session.run(query_geom, ids=node_ids)

            full_geometry = []
            for record in res_geom:
                raw_geom = record['geom']
                if raw_geom and raw_geom != "[]":
                    try:
                        coords = json.loads(raw_geom)
                        full_geometry.extend(coords)
                    except:
                        full_geometry.append([record['u_lat'], record['u_lng']])
                        full_geometry.append([record['v_lat'], record['v_lng']])
                else:
                    full_geometry.append([record['u_lat'], record['u_lng']])
                    full_geometry.append([record['v_lat'], record['v_lng']])


            return self._recursive_clean(full_geometry)

    def calculate_isochrone(self, lat, lng, minutes, traffic_factor=1.0):
        if traffic_factor == 0: traffic_factor = 1.0

        avg_speed_mpm = 583
        radius_m = (minutes / traffic_factor) * avg_speed_mpm

        with self.driver.session(database=self.db_name) as session:
            query = """
            MATCH (p:POI)
            WHERE point.distance(p.location, point({latitude: $lat, longitude: $lng})) < $rad
            RETURN p.name, p.type, p.address, p.lat, p.lng
            LIMIT 700
            """
            res = session.run(query, lat=lat, lng=lng, rad=radius_m)

            found_pois = []
            poi_stats = {}

            for r in res:
                cat = r['p.type']
                d_name = {'school': 'Szkoła', 'pharmacy': 'Apteka', 'cafe': 'Kawiarnia', 'restaurant': 'Restauracja',
                          'supermarket': 'Market', 'convenience': 'Sklep'}.get(cat, cat)
                addr = r['p.address'] if r['p.address'] else "Brak dokładnego adresu"

                poi_obj = {
                    "lat": r['p.lat'],
                    "lng": r['p.lng'],
                    "name": r['p.name'],
                    "type": cat,
                    "display_category": d_name,
                    "address": addr
                }

                found_pois.append(poi_obj)
                poi_stats[d_name] = poi_stats.get(d_name, 0) + 1

            result = {"segments": [], "pois": found_pois, "poi_stats": poi_stats}
            return self._recursive_clean(result)
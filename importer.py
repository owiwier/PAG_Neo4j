import osmnx as ox
from neo4j import GraphDatabase
import json
import math

URI = "bolt://localhost:7687"
AUTH = ("neo4j", "Owiwier2026")
DB_NAME = "torun2"

def haversine_distance(lat1, lon1, lat2, lon2):
    #odległość między dwoma punktami na powierzchni kuli
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def import_data():
    print(f"=== ETAP 1: Pobieranie danych do bazy '{DB_NAME}' ===")

    #model prędkości, współrzędne to ratusz Staromiejski, wokół którego wyznaczana jest strefa
    CENTER_LAT = 53.010272
    CENTER_LNG = 18.604809
    CENTER_RADIUS_M = 2500

    print(" -> Pobieranie sieci drogowej...")
    G = ox.graph_from_place("Toruń, Poland", network_type='drive')

    print(" -> Przeliczanie wag wg modelu (32 km/h centrum; 39 km/h reszta)")

    # Iterujemy po krawędziach, ale musimy mieć dostęp do węzłów, żeby znać ich położenie
    for u, v, data in G.edges(data=True):
        #pobieramy współrzędne węzła początkowego (u) danego odcinka
        node_u_y = G.nodes[u]['y']
        node_u_x = G.nodes[u]['x']

        #dystans od centrum
        dist_to_center = haversine_distance(CENTER_LAT, CENTER_LNG, node_u_y, node_u_x)

        #przypisanie prędkości
        if dist_to_center <= CENTER_RADIUS_M:
            custom_speed = 32
        else:
            custom_speed = 39

        length_m = data.get('length', 10)

        # t = s/v i dodatkowa zamiana z km/h -> m/s
        data['travel_time'] = length_m / (custom_speed / 3.6)
        data['model_speed'] = custom_speed

    print(" -> Pobieranie punktów POI...")
    tags_poi = {'amenity': ['school', 'pharmacy', 'cafe', 'restaurant'], 'shop': ['supermarket', 'convenience']}
    pois = ox.features_from_place("Toruń, Poland", tags=tags_poi)

    pois = pois.to_crs(epsg=3857)
    pois['geometry'] = pois.geometry.centroid
    pois = pois.to_crs(epsg=4326)

    #uzupełniamy brakujące kolumny
    if 'addr:street' not in pois.columns: pois['addr:street'] = ""
    if 'addr:housenumber' not in pois.columns: pois['addr:housenumber'] = ""
    pois['addr:street'] = pois['addr:street'].fillna('')
    pois['addr:housenumber'] = pois['addr:housenumber'].fillna('')

    print("=== ETAP 2: Wysyłanie do Neo4j ===")
    driver = GraphDatabase.driver(URI, auth=AUTH)

    #cypher
    q_constraint = "CREATE CONSTRAINT IF NOT EXISTS FOR (i:Intersection) REQUIRE i.osmid IS UNIQUE"
    q_index = "CREATE POINT INDEX IF NOT EXISTS FOR (n:Intersection) ON (n.location)"
    q_index_poi = "CREATE POINT INDEX IF NOT EXISTS FOR (p:POI) ON (p.location)"

    q_create_node = """
    MERGE (n:Intersection {osmid: $osmid})
    SET n.lat = $lat, n.lng = $lng, 
        n.location = point({latitude: $lat, longitude: $lng})
    """

    q_create_edge = """
    MATCH (u:Intersection {osmid: $u}), (v:Intersection {osmid: $v})
    MERGE (u)-[r:ROAD]->(v)
    SET r.length = $length, 
        r.travel_time = $travel_time,
        r.geometry = $geometry
    """

    q_create_poi = """
    CREATE (p:POI {name: $name, type: $type, address: $addr})
    SET p.location = point({latitude: $lat, longitude: $lng}),
        p.lat = $lat, p.lng = $lng
    """

    def clear_db(tx):
        tx.run("MATCH (n) DETACH DELETE n")

    #database=DB_NAME
    with driver.session(database=DB_NAME) as session:
        print(f" -> Czyszczenie bazy '{DB_NAME}'...")
        session.execute_write(clear_db)

        print(" -> Tworzenie indeksów...")
        session.run(q_constraint)
        session.run(q_index)
        session.run(q_index_poi)

        print(f" -> Importowanie {len(G.nodes)} skrzyżowań...")
        for node_id, data in G.nodes(data=True):
            session.run(q_create_node, osmid=node_id, lat=data['y'], lng=data['x'])

        print(f" -> Importowanie {len(G.edges)} ulic...")
        for u, v, data in G.edges(data=True):
            geom_str = "[]"
            if 'geometry' in data:
                coords = [[p[1], p[0]] for p in data['geometry'].coords]
                geom_str = json.dumps(coords)

            session.run(q_create_edge, u=u, v=v,
                        length=data.get('length', 0),
                        travel_time=data.get('travel_time', 0),
                        geometry=geom_str)

        print(f" -> Importowanie {len(pois)} punktów POI...")
        for idx, row in pois.iterrows():
            name = row['name'] if 'name' in row and row['name'] else row.get('amenity', row.get('shop', 'POI'))
            ptype = row.get('amenity', row.get('shop', 'Unknown'))
            street = str(row['addr:street']).strip()
            number = str(row['addr:housenumber']).strip()
            addr = f"{street} {number}".strip()

            session.run(q_create_poi, name=name, type=str(ptype), addr=addr,
                        lat=row.geometry.y, lng=row.geometry.x)

    driver.close()
    print(f"Dane w bazie {DB_NAME}.")


if __name__ == "__main__":
    import_data()
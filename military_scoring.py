import  itertools
from    codec import serialize_packet
from    scoring_constants import(
    AGE_END, SCORE_REPORT, GAME_END, ERROR,
    DISCONNECT, AGE_MISMATCH_ERR, SCORE_MISMATCH_ERR, TIMEOUT_DISC,
)

def win_points_military_for_age(age):
    if age == 1:
        return 1
    
    elif age == 2:
        return 3
    
    elif age == 3:
        return 5

    raise ValueError(f"Invalid age: {age}")

def shields_compared_versus_neighbor(age, my_shields, neighbor_shields):
    if my_shields > neighbor_shields:
        return {
            "win_points": win_points_military_for_age(age),
            "lose_tokens": 0,
        }

    if my_shields < neighbor_shields:
        return {
            "win_points": 0,
            "lose_tokens": 1,
        }

    return {
        "win_points": 0,
        "lose_tokens": 0,
    }

def age_resolve_military(age, seat, ring_seats, shields_by_seat, active_seats):
    i = len(ring_seats)
    pos = ring_seats.index(seat)

    left_seat = None

    for offset in range(1, i):
        candidate = ring_seats[(pos - offset) % i]
        if candidate in active_seats:
            left_seat = candidate
            break

    right_seat = None
    
    for offset in range(1, i):
        candidate = ring_seats[(pos + offset) % i]
        if candidate in active_seats:
            right_seat = candidate
            break
    
    my_shields = shields_by_seat.get(seat, 0)
    left_res = (
        shields_compared_versus_neighbor(age, my_shields, shields_by_seat.get(left_seat, 0))
        
        if left_seat is not None

        else
        {
            "win_points": 0,
            "lose_tokens": 0,
        }
    )

    right_res = (
        shields_compared_versus_neighbor(age, my_shields, shields_by_seat.get(right_seat, 0))
        
        if right_seat is not None

        else
        {
            "win_points": 0,
            "lose_tokens": 0,
        }
    )

    wp_sum = left_res["win_points"] + right_res["win_points"]
    lt_sum = left_res["lose_tokens"] + right_res["lose_tokens"]
    tokens_net = wp_sum - lt_sum

    return {
        "age": age,
        "seat": seat,
        "left_seat": left_seat,
        "right_seat": right_seat,
        "shields": my_shields,
        "left_result": left_res,
        "right_result": right_res,
        "win_points": wp_sum,
        "lose_tokens": lt_sum,
        "tokens_net": tokens_net,
    }

def check_peer_end_age(awaited_shields, stated_shields):
    return awaited_shields == stated_shields

def compute_scientific_score(tablets, compasses, gears, wildcards = 0):
    top_score = 0

    for combo in itertools.product(("T", "C", "G"), repeat = max(0, wildcards)):
        t = tablets + combo.count("T")
        c = compasses + combo.count("C")
        g = gears + combo.count("G")

        score = (t * t) + (c * c) + (g * g) + (7 * min(t, c, g))

        if score > top_score:
            top_score = score
        
    return top_score

def compute_treasury_score(coins):
    return max(0, coins) // 3

def make_score_account(
    military, wonder, guilds, scientific, coins, civilian, commercial,
):
    
    treasury = compute_treasury_score(coins)
    total = treasury + military + civilian + guilds + wonder + commercial + scientific

    return {
        "treasury": treasury,
        "military": military,
        "civilian": civilian,
        "guilds": guilds,
        "wonder": wonder,
        "commercial": commercial,
        "scientific": scientific,
        "total": total,
    }

def check_score_account(awaited_account, gained_account):
    groups = ("treasury", "military", "civilian", "guilds", "wonder", "commercial", "scientific")

    if not all(i in gained_account for i in groups + ("total",)):
        return False
    
    calculated_sum = sum(gained_account[i] for i in groups)

    if gained_account["total"] != calculated_sum:
        return False
    
    return all(gained_account[i] == awaited_account[i] for i in groups + ("total",))

def make_end_game_payload(seat_scores, seat_coins):
    final_scores = []

    for seat in sorted(seat_scores.keys()):
        score_val = seat_scores[seat].get("total", seat_scores[seat].get("sum", 0))
        final_scores.append(
            {
                "seat": seat,
                "total": score_val,
                "coins": seat_coins.get(seat, 0),
            }
        )
    
    winner = max(
        final_scores, 
        key = lambda entry: (entry["total"], entry["coins"], entry["seat"]),
    )

    return {
        "winner_seat": winner["seat"],
        "final_scores": final_scores,
    }

def build_end_age_packet(session_id, sender_peer_id, seq, ack, age, shields, flags = 0):
    body = {"age": age, "shields": shields}
    return serialize_packet(AGE_END, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)

def build_score_account_packet(session_id, sender_peer_id, seq, ack, account, flags = 0):
    return serialize_packet(SCORE_REPORT, session_id, sender_peer_id, account, flags=flags, seq_num=seq, ack_num=ack)

def build_end_game_packet(session_id, sender_peer_id, seq, ack, seat_scores, seat_coins, flags = 0):
    body = make_end_game_payload(seat_scores, seat_coins)
    return serialize_packet(GAME_END, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)

def build_error_packet(session_id, sender_peer_id, seq, ack, code, offending_peer, detail, incident_id = None, flags = 0):
    body = {"code": code, "offending_peer": offending_peer, "detail": detail}

    if incident_id is not None:
        body["incident_id"] = incident_id

    return serialize_packet(ERROR, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)

def build_disconnect_packet(session_id, sender_peer_id, seq, ack, reason = TIMEOUT_DISC, flags = 0):
    body = {"reason": reason}
    return serialize_packet(DISCONNECT, session_id, sender_peer_id, body, flags=flags, seq_num=seq, ack_num=ack)

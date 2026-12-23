import json, sys
sys.argv = ["x"]
exec(open("/lab/lab.py").read().split("ROUTES = {")[0])
g = []
t = ex(P1, {"swap": {"input_token": "Token1", "input_amount": str(50 * M), "min_output": "1"}}, funds=f"{50*M}uaxm"); g.append(("AXM→A", int(t["gas_used"])))
t1 = ex(A, {"increase_allowance": {"spender": P2, "amount": str(40 * M), "expires": None}})
t2 = ex(P2, {"swap": {"input_token": "Token1", "input_amount": str(40 * M), "min_output": "1"}}); g.append(("A→B (+разрешение)", int(t1["gas_used"]) + int(t2["gas_used"])))
t1 = ex(B, {"increase_allowance": {"spender": P3, "amount": str(40 * M), "expires": None}})
t2 = ex(P3, {"swap": {"input_token": "Token2", "input_amount": str(40 * M), "min_output": "1"}}); g.append(("B→AXM (+разрешение)", int(t1["gas_used"]) + int(t2["gas_used"])))
t = ex(A, {"transfer": {"recipient": VAL, "amount": "1"}}); base = int(t["gas_used"])
print(g, "простая транзакция cw20:", base)

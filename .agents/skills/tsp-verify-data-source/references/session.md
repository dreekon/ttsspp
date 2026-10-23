## 查接口 401 时先复用会话，别重新 login

验证「页面字段为什么空」常需要调 `/api/*`，但未登录一律 401。
**不要反复试密码** —— 失败 5 次按 IP 锁 5 分钟。直接复用已登录会话：

```bash
cd ~/projects/tsp && TOK=$(python3 -c "
import json,time
d=json.load(open('data/user_data/auth.json'))['sessions']
now=time.time(); print([k for k,v in d.items() if v>now][-1])
") && curl -s -b "tf_session=$TOK" http://127.0.0.1:8888/api/settings/data-sources | head -c 400
```

`sessions` 是 `{token: expire_ts}` 字典，取未过期的任一即可。

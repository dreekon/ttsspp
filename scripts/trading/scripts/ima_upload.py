#!/usr/bin/env python3
"""上传回测结果CSV到IMA知识库"""
import json, os, subprocess, sys, datetime

KB_ID = "_VdHbLigAZpLiXK74rpKF8Ahj1dqCKgGxmSSBUQQBhI="  # 股海浮舟

def ima_api(api_path, body):
    cjs = os.path.expanduser("~/.hermes/skills/ima/ima_api.cjs")
    cmd = ["node", cjs, api_path, json.dumps(body, ensure_ascii=False)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise Exception(f"IMA API 错误: {r.stderr}")
    return json.loads(r.stdout)

def upload_csv(file_path, kb_id=KB_ID):
    """上传CSV到IMA知识库，返回True/False"""
    if not os.path.exists(file_path):
        print(f"  ⚠️ 文件不存在: {file_path}")
        return False

    fname = os.path.basename(file_path)
    fsize = os.path.getsize(file_path)
    fext = os.path.splitext(fname)[1].lstrip(".").lower()
    mtype = 9  # txt/csv
    ctype = "text/csv"

    try:
        # 1. 重名检查
        r = ima_api("openapi/wiki/v1/check_repeated_names", {
            "params": [{"name": fname, "media_type": mtype}],
            "knowledge_base_id": kb_id,
        })
        if r.get("code") == 0:
            results = r.get("data", {}).get("results", [])
            if results and results[0].get("is_repeated"):
                ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                base = os.path.splitext(fname)[0]
                fname = f"{base}_{ts}.{fext}"

        # 2. create_media
        r = ima_api("openapi/wiki/v1/create_media", {
            "file_name": fname, "file_size": fsize,
            "content_type": ctype, "knowledge_base_id": kb_id, "file_ext": fext,
        })
        if r.get("code") != 0:
            print(f"  ⚠️ create_media 失败: {r.get('msg', '?')}")
            return False

        data = r.get("data", {})
        media_id = data.get("media_id")
        upload_path = data.get("upload_path")
        if not upload_path:
            print(f"  ⚠️ 无upload_path, media_id={media_id}")
            return False

        # 3. COS上传
        from qcloud_cos import CosConfig, CosS3Client
        config = CosConfig(
            Region=upload_path.get("region"),
            SecretId=upload_path.get("tmp_secret_id"),
            SecretKey=upload_path.get("tmp_secret_key"),
            Token=upload_path.get("session_token"))
        client = CosS3Client(config)
        with open(file_path, "rb") as fp:
            resp = client.put_object(
                Bucket=upload_path["bucket"],
                Body=fp,
                Key=upload_path["file_key"],
                ContentType=ctype,
            )

        # 4. add_knowledge
        r = ima_api("openapi/wiki/v1/add_knowledge", {
            "media_id_list": [media_id],
            "knowledge_base_id": kb_id,
        })
        if r.get("code") != 0:
            print(f"  ⚠️ add_knowledge 失败: {r.get('msg', '?')}")
            return False

        print(f"  ✅ 已上传: {fname} → 股海浮舟")
        return True

    except Exception as e:
        print(f"  ⚠️ 上传异常: {e}")
        return False

if __name__ == '__main__':
    file = sys.argv[1] if len(sys.argv) > 1 else "/Users/admin/projects/backtest/etf_v7/results/S8_to_S9_step_by_step.csv"
    upload_csv(file)

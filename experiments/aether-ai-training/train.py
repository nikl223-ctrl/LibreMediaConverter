import os, json, time, subprocess, pathlib, hashlib, zipfile, random, math
import torch, pandas as pd, requests
from transformers import AutoModelForCausalLM, AutoTokenizer
from peft import PeftModel
from safetensors.torch import load_file
W=int(os.environ["WORKER"]); N=20; STEPS=24
assert 1<=W<=N
ROOT=pathlib.Path("work"); ROOT.mkdir(exist_ok=True)
REMOTE=f"/workers/{W:02d}"
def sftp(lines):
    for attempt in range(3):
        try:
            subprocess.run(["sftp","-q","-oBatchMode=yes","-oStrictHostKeyChecking=yes","-oConnectTimeout=15","-P",os.environ["SFTP_PORT"],"-b","-",os.environ["SFTP_USER"]+"@"+os.environ["SFTP_HOST"]],input="\n".join(lines)+"\n",text=True,check=True,timeout=120)
            return
        except (subprocess.SubprocessError,OSError):
            if attempt==2: raise
            time.sleep(2**attempt)
def upload(path,name):
    tmp=f"{REMOTE}/{name}.{os.environ['GITHUB_RUN_ID']}.{os.environ['GITHUB_RUN_ATTEMPT']}.tmp"
    sftp([f"put {path} {tmp}",f"rename {tmp} {REMOTE}/{name}"])
def status(state,step,loss=None):
    f=ROOT/"status.json"
    f.write_text(json.dumps(dict(state=state,step=step,total=STEPS,loss=loss)))
    upload(f,"status.json")
step=0
try:
    status("Vorbereitung",0)
    sftp(["get /input/previous.zip work/previous.zip"])
    assert hashlib.sha256((ROOT/"previous.zip").read_bytes()).hexdigest()=="25b6911ea8a700c65a00682ff4a648660c777ed70a02637f5ee87fdb4ca89836"
    previous=ROOT/"previous"; previous.mkdir(exist_ok=True)
    with zipfile.ZipFile(ROOT/"previous.zip") as z:
        for name in ("adapter_config.json","adapter_model.safetensors","metrics.json"):
            (previous/name).write_bytes(z.read(name))
    old=json.loads((previous/"metrics.json").read_text())
    used=set(old["train_ids"]+old["valid_ids"])
    name="Qwen/Qwen2.5-1.5B-Instruct"; rev="989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
    torch.set_num_threads(4); torch.set_num_interop_threads(1); torch.manual_seed(42)
    tok=AutoTokenizer.from_pretrained(name,revision=rev)
    url="https://huggingface.co/datasets/OpenAssistant/oasst1/resolve/main/data/train-00000-of-00001-b42a775f407cee45.parquet"
    with requests.get(url,timeout=(15,120),stream=True) as resp:
        resp.raise_for_status()
        with open(ROOT/"data.parquet","wb") as f:
            for chunk in resp.iter_content(1024*1024): f.write(chunk)
    df=pd.read_parquet(ROOT/"data.parquet").set_index("message_id")
    rows=[]
    for i,a in df[(df.lang.isin(["de","en"]))&(df.role=="assistant")&(df["rank"]==0)&(~df.deleted.fillna(True))].sort_index().iterrows():
        if i in used or a.parent_id not in df.index: continue
        if int(hashlib.sha256(str(i).encode()).hexdigest(),16)%N!=W-1: continue
        p=df.loc[a.parent_id]
        if p.lang!=a.lang or p.deleted or pd.notna(p.parent_id): continue
        x=tok.encode(tok.apply_chat_template([dict(role="user",content=p.text)],tokenize=False,add_generation_prompt=True),add_special_tokens=False)
        y=tok.encode(a.text,add_special_tokens=False)+[tok.eos_token_id]
        if len(y)>=18 and len(x)+len(y)<=256: rows.append((x+y,[-100]*len(x)+y,str(i)))
    random.Random(42).shuffle(rows)
    assert len(rows)>=STEPS, f"Only {len(rows)} usable rows"
    model=AutoModelForCausalLM.from_pretrained(name,revision=rev,torch_dtype=torch.float32,low_cpu_mem_usage=True)
    model.config.use_cache=False
    model=PeftModel.from_pretrained(model,previous,is_trainable=True)
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant":False})
    model.train()
    params=[p for p in model.parameters() if p.requires_grad]
    opt=torch.optim.AdamW(params,lr=2e-5)
    for step in range(1,STEPS+1):
        ids,labels,_=rows[step-1]
        opt.zero_grad(set_to_none=True)
        loss=model(input_ids=torch.tensor([ids]),labels=torch.tensor([labels])).loss
        if not math.isfinite(loss.item()): raise RuntimeError("nonfinite loss")
        loss.backward(); torch.nn.utils.clip_grad_norm_(params,1,error_if_nonfinite=True); opt.step()
        print(f"STEP {step}/{STEPS}: {loss.item():.4f}",flush=True)
        if step%6==0 or step==STEPS:
            dest=ROOT/"adapter"; model.save_pretrained(dest,safe_serialization=True)
            pack=ROOT/f"step{step}.zip"
            with zipfile.ZipFile(pack,"w",compression=zipfile.ZIP_DEFLATED) as z:
                for n in ("adapter_config.json","adapter_model.safetensors"): z.write(dest/n,n)
                z.writestr("metrics.json",json.dumps(dict(worker=W,step=step,train_ids=[r[2] for r in rows[:step]],loss=loss.item())))
            upload(pack,pack.name)
        status("Abgeschlossen" if step==STEPS else "Training",step,loss.item())
except Exception:
    try: status("Fehler",step)
    except Exception: pass
    raise


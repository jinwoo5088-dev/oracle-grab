# -*- coding: utf-8 -*-
"""
GitHub Actions에서 오라클 무료 ARM 서버 잡기 (PC 꺼져 있어도 됨)

  - 서버(pj-server)가 없으면: 1코어·6GB로 만들기 시도 (60초마다, 한 번 실행에 몇 분간)
  - 서버가 있으면: 4코어·24GB로 키우기 시도
  - 4코어·24GB가 되면: 텔레그램 알림 후 done 파일을 남김 → 워크플로가 스스로 꺼짐

필요한 GitHub Secrets
  OCI_CONFIG  : 오라클 API 설정 내용 (oci_config 파일 내용 그대로)
  OCI_KEY     : 오라클 API 개인키 (.pem 파일 내용 그대로)
  TG_TOKEN    : 텔레그램 봇 토큰
  TG_CHAT     : 텔레그램 채팅 ID
서버 자동 설치용 (있으면 서버가 처음 켜질 때 server/bootstrap.sh가 알아서 설치)
  PJ_ENV            : PJ Company .env 파일 내용
  KIWOOM_APPKEY     : 키움 appkey
  KIWOOM_SECRETKEY  : 키움 secretkey
  TS_AUTHKEY        : Tailscale 인증 키
"""
import base64
import argparse
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import oci

NAME = os.getenv("SERVER_NAME", "pj-server")
SHAPE = "VM.Standard.A1.Flex"
SMALL = (1.0, 6.0)
BIG = (4.0, 24.0)
DISK_GB = 100
HERE = os.path.dirname(os.path.abspath(__file__))
PUBKEY = open(os.path.join(HERE, "ssh_public_key.pub"), encoding="utf-8").read().strip()


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def tg(text):
    tok, chat = os.getenv("TG_TOKEN", ""), os.getenv("TG_CHAT", "")
    if not tok or not chat:
        log("(텔레그램 없음) " + text)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=15)
    except Exception as e:
        log(f"텔레그램 오류: {type(e).__name__}")


def load_cfg():
    raw = os.getenv("OCI_CONFIG", "")
    key = os.getenv("OCI_KEY", "")
    if not raw or not key:
        sys.exit("OCI_CONFIG / OCI_KEY 비밀값이 없어요")
    key_path = os.path.join(os.getenv("RUNNER_TEMP", "/tmp"), "oci_key.pem")
    with open(key_path, "w") as f:
        f.write(key.strip() + "\n")
    os.chmod(key_path, 0o600)
    cfg = {}
    for line in raw.splitlines():
        m = re.match(r"\s*(\w+)\s*=\s*(.+?)\s*$", line)
        if m and m.group(1) in ("user", "fingerprint", "tenancy", "region"):
            cfg[m.group(1)] = m.group(2)
    cfg["key_file"] = key_path
    oci.config.validate_config(cfg)
    return cfg


BOOTSTRAP_URL = "https://raw.githubusercontent.com/jinwoo5088-dev/oracle-grab/main/server/bootstrap.sh"


def user_data():
    """서버가 처음 켜질 때 실행할 cloud-init (비밀값은 base64로 /etc/pj/secrets.env에)."""
    enc = lambda v: base64.b64encode(v.strip().encode()).decode() if v and v.strip() else ""
    lines = [f"{k}_B64={enc(os.getenv(k, ''))}" for k in
             ("TG_TOKEN", "TG_CHAT", "PJ_ENV", "KIWOOM_APPKEY", "KIWOOM_SECRETKEY", "TS_AUTHKEY")]
    secrets = "\n".join("      " + l for l in lines)
    cfg = f"""#cloud-config
write_files:
  - path: /etc/pj/secrets.env
    permissions: '0600'
    content: |
{secrets}
runcmd:
  - [bash, -c, "curl -fsSL {BOOTSTRAP_URL} -o /usr/local/bin/pj-bootstrap && chmod +x /usr/local/bin/pj-bootstrap && systemd-run --unit pj-bootstrap /usr/local/bin/pj-bootstrap"]
"""
    return base64.b64encode(cfg.encode()).decode()


def capacity_err(e):
    t = f"{e.code} {e.message}".lower()
    return e.status in (429, 500, 503) or "capacity" in t or "limitexceeded" in t


class Grab:
    def __init__(self, cfg):
        self.cfg, self.ten = cfg, cfg["tenancy"]
        self.c = oci.core.ComputeClient(cfg)
        self.n = oci.core.VirtualNetworkClient(cfg)
        self.i = oci.identity.IdentityClient(cfg)
        self._subnet = self._image = None

    def instance(self):
        items = oci.pagination.list_call_get_all_results(
            self.c.list_instances, compartment_id=self.ten, display_name=NAME).data
        alive = [x for x in items if x.lifecycle_state not in ("TERMINATED", "TERMINATING")]
        return alive[0] if alive else None

    def subnet(self):
        if self._subnet:
            return self._subnet
        M, n, comp = oci.core.models, self.n, self.ten
        vcns = [v for v in n.list_vcns(compartment_id=comp).data
                if v.display_name == "pj-vcn" and v.lifecycle_state == "AVAILABLE"]
        if vcns:
            vcn = vcns[0]
        else:
            log("네트워크 만드는 중")
            vcn = n.create_vcn(M.CreateVcnDetails(compartment_id=comp, display_name="pj-vcn",
                                                  cidr_blocks=["10.0.0.0/16"], dns_label="pjvcn")).data
            oci.wait_until(n, n.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
        subs = [s for s in n.list_subnets(compartment_id=comp, vcn_id=vcn.id).data
                if s.display_name == "pj-subnet" and s.lifecycle_state == "AVAILABLE"]
        if subs:
            self._subnet = subs[0].id
            return self._subnet
        igws = n.list_internet_gateways(compartment_id=comp, vcn_id=vcn.id).data
        igw = igws[0] if igws else n.create_internet_gateway(M.CreateInternetGatewayDetails(
            compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name="pj-igw")).data
        rt = n.get_route_table(vcn.default_route_table_id).data
        if not any(r.destination == "0.0.0.0/0" for r in rt.route_rules):
            n.update_route_table(rt.id, M.UpdateRouteTableDetails(route_rules=list(rt.route_rules) + [
                M.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
        sub = n.create_subnet(M.CreateSubnetDetails(compartment_id=comp, vcn_id=vcn.id, display_name="pj-subnet",
                                                    cidr_block="10.0.0.0/24", dns_label="pjsub",
                                                    prohibit_public_ip_on_vnic=False)).data
        oci.wait_until(n, n.get_subnet(sub.id), "lifecycle_state", "AVAILABLE")
        log("네트워크 준비 완료")
        self._subnet = sub.id
        return self._subnet

    def image(self):
        if not self._image:
            imgs = self.c.list_images(compartment_id=self.ten, operating_system="Canonical Ubuntu",
                                      operating_system_version="24.04", shape=SHAPE,
                                      sort_by="TIMECREATED", sort_order="DESC").data
            imgs = [x for x in imgs if "Minimal" not in x.display_name] or imgs
            self._image = imgs[0].id
        return self._image

    def launch(self):
        M = oci.core.models
        ads = [a.name for a in self.i.list_availability_domains(self.ten).data]
        last = None
        for ad in ads:
            try:
                return self.c.launch_instance(M.LaunchInstanceDetails(
                    availability_domain=ad, compartment_id=self.ten, display_name=NAME, shape=SHAPE,
                    shape_config=M.LaunchInstanceShapeConfigDetails(ocpus=SMALL[0], memory_in_gbs=SMALL[1]),
                    source_details=M.InstanceSourceViaImageDetails(image_id=self.image(),
                                                                   boot_volume_size_in_gbs=DISK_GB),
                    create_vnic_details=M.CreateVnicDetails(subnet_id=self.subnet(), assign_public_ip=True),
                    metadata={"ssh_authorized_keys": PUBKEY, "user_data": user_data()})).data
            except oci.exceptions.ServiceError as e:
                last = e
                if not capacity_err(e):
                    raise
        raise last

    def public_ip(self, inst_id):
        for _ in range(18):
            for a in self.c.list_vnic_attachments(compartment_id=self.ten, instance_id=inst_id).data:
                if a.lifecycle_state == "ATTACHED":
                    ip = self.n.get_vnic(a.vnic_id).data.public_ip
                    if ip:
                        return ip
            time.sleep(10)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=8)
    a = ap.parse_args()
    g = Grab(load_cfg())
    end = time.time() + a.minutes * 60
    tries = 0
    grow_tried = False
    while time.time() < end:
        inst = g.instance()
        if inst is None:
            tries += 1
            try:
                new = g.launch()
                log("서버 잡힘!")
                ip = g.public_ip(new.id)
                tg(f"🎉 오라클 서버 잡았어요! (1코어·6GB)\n이름: {NAME}\nIP: {ip or '확인 중'}\n"
                   f"서버가 스스로 설치를 시작해요. 진행 상황도 텔레그램으로 와요.\n"
                   f"그다음 4코어·24GB로 키우기를 계속 시도할게요.")
                continue
            except oci.exceptions.ServiceError as e:
                if capacity_err(e):
                    log(f"자리 없음 ({tries}번째)")
                else:
                    log(f"오류: {e.status} {e.code} {e.message}")
                    tg(f"⚠️ 서버 잡기 오류: {e.status} {e.code}\n{str(e.message)[:200]}")
                    return 1
            time.sleep(60)
            continue

        sc = inst.shape_config
        if sc.ocpus >= BIG[0] and sc.memory_in_gbs >= BIG[1]:
            log("이미 4코어·24GB - 할 일 끝")
            tg(f"🚀 서버가 {sc.ocpus:.0f}코어·{sc.memory_in_gbs:.0f}GB가 됐어요. 자동 잡기는 여기서 끝나요.")
            open(os.path.join(HERE, "done"), "w").write("1")
            return 0
        if inst.lifecycle_state != "RUNNING":
            log(f"서버 상태 {inst.lifecycle_state} - 기다림")
            time.sleep(60)
            continue
        if grow_tried:          # 한 번 실행에 키우기는 한 번만 (재시작 반복 방지)
            break
        grow_tried = True
        try:
            g.c.update_instance(inst.id, oci.core.models.UpdateInstanceDetails(
                shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(ocpus=BIG[0], memory_in_gbs=BIG[1])))
            log("키우기 요청 성공")
            tg("⏫ 4코어·24GB로 키우는 중이에요. 서버가 1~2분 재시작돼요.")
        except oci.exceptions.ServiceError as e:
            log(f"키우기: 자리 없음 ({e.status})" if capacity_err(e) else f"키우기 오류: {e.status} {e.code}")
        break
    return 0


if __name__ == "__main__":
    sys.exit(main())

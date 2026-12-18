"""Prepare the pinned linux/amd64 Node runtime for Docker build, on any host."""
import hashlib,tarfile,urllib.request,io,sys
from pathlib import Path
URL='https://nodejs.org/dist/v22.23.4/node-v22.23.4-linux-x64.tar.xz'
SHA256='1805bcd35e6815559bd2eb97db438d3fdb0eb3a5e6a977b7c1badca76337e9ce'
data=Path(sys.argv[1]).read_bytes() if len(sys.argv)>1 else urllib.request.urlopen(URL,timeout=60).read()
assert hashlib.sha256(data).hexdigest()==SHA256,'Node archive checksum mismatch'
root=Path(sys.argv[2]) if len(sys.argv)>2 else Path(__file__).resolve().parent/'node-runtime'
root.mkdir(parents=True,exist_ok=True)
with tarfile.open(fileobj=io.BytesIO(data),mode='r:xz') as archive:
 for src,dst in [('bin/node','node'),('LICENSE','LICENSE')]:
  (root/dst).write_bytes(archive.extractfile('node-v22.23.4-linux-x64/'+src).read())
(root/'node').chmod(0o755)
print('Node v22.23.4 verified and extracted')

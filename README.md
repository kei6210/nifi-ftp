# nifi-ftp
車輪の再発明
標準プロセッサがFTPサーバーとの相性で上手く動作しない場合にpython標準ライブラリで対応可能なことがある。

## 使い方
ExecuteStreamCommandプロセッサでこのスクリプトを指定して、適切な引数を与える。

## Listで履歴管理を行うフローの一例
※要Controller Service
- RedisConnectionPool
- RedisDistributedMapCacheClientService
```mermaid
flowchart TD
    A[GenerateFlowFile Run Once] --> B[FetchDistributedMapCache ListedEntities]
    B -->|success| C1[CompressContent]
    B -->|not found| C2[ReplaceText]
    C1 -->|.json array| E{ExecuteStreamCommand}
    C2 -->|empty .json array| E{ExecuteStreamCommand list_ftp.py}
    E -->|output .json array| F1[SplitJson]
    F1 -->|original| G[CompressContent]
    G -->|.json.gz| H[PutDistributedMapCache ListedEntities]
    H --> I[ControlRate]
    I --> B
    F1 -->|split| F2[EvaluateJsonPath]
    F2 -->|get attribute path, filename| F3[RouteOnAttribute]
    F3 -->|new| F4[ExecuteStreamCommand fetch_ftp.py]
    F3 -->|seen| T(Terminate)
    F4 -->|get content| F5[PutSFTP]
```

## 各プロセッサの設定
### ExecuteStreamCommand list_ftp
- Command Path:`/usr/bin/python3`
- Command Arguments:`/opt/nifi/pipeline/list_ftp.py;--host;${ftp.host};--port;${ftp.port};--user;${ftp.user};--remote-path;${ftp.remote.dir}`
- Ignore STDIN:`False`
- Output MIME Type:`application/json`
- FTP_PASSWORD:`<FTPサーバのパスワード>`※動的プロパティ
### SplitJson
- JsonPath Expression:`$[*]`
### EvaluateJsonPath
- filename:`$.filename`※動的プロパティ
- path:`$.path`※動的プロパティ
- rel_dir:`$.rel_dir`※動的プロパティ
- status:`$.status`※動的プロパティ
### RouteOnAttribute
- new:`${status:equals('new')}`※動的プロパティ
- seen:`${status:equals('seen')}`※動的プロパティ
### ExecuteStreamCommand fetch_ftp
- Command Path:`/usr/bin/python3`
- Command Arguments:`/opt/nifi/pipeline/fetch_ftp.py;--host;${ftp.host};--port;${ftp.port};--user;${ftp.user};--remote-file;${path}/${filename}`
- Ignore STDIN:`True`
- FTP_PASSWORD:`<FTPサーバのパスワード>`※動的プロパティ

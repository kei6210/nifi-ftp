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

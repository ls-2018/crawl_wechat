import os.path

# 统一配置源（打包：只读 wx.yaml；调试：项目 .env 优先，wx.yaml 补缺）。
# 导入即按模式注入环境变量，之后本模块再读 os.getenv。
import weread_crawler.config  # noqa: F401

db_host = os.getenv("DB_HOST", '127.0.0.1')
db_port = int(os.getenv("DB_PORT", '13306'))
db_user = os.getenv("DB_USER", 'root')
db_password = os.getenv('DB_PASSWORD', 'wechat123')
db_charset = 'utf8mb4'

query_db = os.getenv("QUERY_DB", 'wechat_query')
query_table = os.getenv("QUERY_TABLE", 'article_info')

data_path = os.getenv("DATA_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data'))
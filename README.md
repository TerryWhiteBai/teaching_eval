# 交大学生评教

在本目录运行，需要 Python 3.13、uv 和 Google Chrome。

```bash
uv run evaluate.py
```

脚本用 `python-dotenv` 在运行时获取本目录 `.env` 的凭据，复用 `auth/login.py` 的 jAccount 登录流程和验证码识别。自动识别使用项目原有的 `geek.sjtu.edu.cn` 服务。需要手动输入时加 `--manual-captcha`，在 Chrome 中查看验证码并在终端输入。若要求二次验证，按终端提示操作。

脚本会遍历所有页面，处理未评和已保存的问卷，并按课程和教师逐项确认提交状态。每题选「非常认同」或同等最高档，评语填「无」。如果提交响应超时，脚本会重新查询该项状态。网站明确拒绝某一项时，脚本会显示教务提示并继续处理其余问卷。

如需预检所有待评问卷，可以运行 `uv run evaluate.py --dry-run`。脚本识别 `JACCOUNT_USERNAME` / `JACCOUNT_PASSWORD`、`USERNAME` / `PASSWORD` 等常用变量名。其他命名可通过 `--user-key 账号变量名 --password-key 密码变量名` 指定，只传变量名。

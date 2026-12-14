# lldb 脚本：断点 CCKeyDerivationPBKDF，记录 passphrase/salt/迭代次数
# 用法见 run_hook.sh；日志 -> /private/tmp/pbkdf2.log
import lldb  # noqa: F401


def cb(frame, bp_loc, internal_dict):
    proc = frame.GetThread().GetProcess()

    def rd(addr, n):
        if n <= 0 or n > 4096:
            return b""
        err = lldb.SBError()
        d = proc.ReadMemory(addr, n, err)
        return d if not err.Fail() else b"<rdfail>"

    regs = frame.GetRegisters()

    def reg(name):
        for s in regs:
            for r in s:
                if r.GetName() == name:
                    return r.GetValueAsUnsigned()
        return 0

    algo = reg("x0")
    pw_p, pw_n = reg("x1"), reg("x2")
    salt_p, salt_n = reg("x3"), reg("x4")
    prf, rounds = reg("x5"), reg("x6")
    pw = rd(pw_p, pw_n)
    salt = rd(salt_p, salt_n)
    line = (f"algo={algo} prf={prf} rounds={rounds} pwlen={pw_n} "
            f"pw={pw.hex()} salt={salt.hex()}\n")
    with open("/private/tmp/pbkdf2.log", "a") as f:
        f.write(line)
    print("[pbkdf2] rounds=%d pwlen=%d salt=%s" % (rounds, pw_n, salt.hex()[:32]))
    return False  # 继续运行

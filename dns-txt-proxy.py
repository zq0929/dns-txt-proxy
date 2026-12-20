#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import socket
import threading
import time
import dns.resolver
import argparse
import select
import os
import ipaddress
from collections import deque
import logging
from logging.handlers import TimedRotatingFileHandler
from typing import Optional, Tuple, List, Dict
import configparser
import sys

SocketAddress = Tuple[str, int]
UDPClientMap = Dict[SocketAddress, float]


def _txt_to_text(ans) -> str:
    """把一条 TXT 答案还原成字符串。

    TXT 记录可能被拆成多个字符串（"1.2.3.4" ":5000"），
    ans.to_text() 会得到 '"1.2.3.4" ":5000"'，直接 strip('"') 会拼出错误结果，
    这里按 dnspython 提供的 strings 字段原样拼接。
    """
    strings = getattr(ans, 'strings', None)
    if strings:
        return b''.join(strings).decode('utf-8', errors='ignore')
    return ans.to_text().replace('"', '')


def parse_txt_endpoint(text: str) -> Optional[SocketAddress]:
    """解析 TXT 中的 "IP:端口"（兼容 IPv6 与 [IPv6]:端口）。

    :return: 合法则返回 (ip, port)，否则返回 None
    """
    text = text.strip().strip('"').strip()
    if not text:
        return None

    if text.startswith('['):
        # [2001:db8::1]:5000
        end = text.find(']')
        if end < 0 or not text[end + 1:].startswith(':'):
            return None
        ip, port_str = text[1:end], text[end + 2:]
    else:
        # 修复：IPv6 里本身就有冒号，必须用 rsplit 从最后一段切
        ip, _, port_str = text.rpartition(':')
        if not ip:
            return None

    ip = ip.strip()
    port_str = port_str.strip()
    if not ip or not port_str.isdigit():
        return None
    port = int(port_str)
    if not 1 <= port <= 65535:
        return None
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None
    return (ip, port)


def get_log_path(log_file: Optional[str]) -> Optional[str]:
    """获取日志文件路径"""
    if log_file:
        return log_file
    return None  # 不指定则返回 None，表示不写文件

def setup_logging(log_path: Optional[str]):
    """统一初始化日志，支持按天分割，不指定路径则只输出到终端"""
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)

    # 修复：Windows 英文系统下 stdout 是 cp1252，日志里的中文会抛
    # UnicodeEncodeError 导致代理线程直接崩掉。
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc and enc not in ("utf8", "utf8mb4"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    handlers = [logging.StreamHandler()]
    if log_path:
        # 修复：log_file 为相对路径（如 "dns-txt-proxy.log"）时
        # os.path.dirname() 返回空串，os.makedirs('') 会抛 FileNotFoundError
        log_dir = os.path.dirname(os.path.abspath(log_path))
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            log_path, when="midnight", interval=1, backupCount=7, encoding="utf-8"
        )
        file_handler.suffix = "%Y-%m-%d"
        handlers.append(file_handler)

    logging.basicConfig(
        level=logging.INFO,
        format='[%(asctime)s] %(levelname)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        handlers=handlers
    )

class SectionLoggerAdapter(logging.LoggerAdapter):
    """给日志加 [section] 前缀"""
    def process(self, msg, kwargs):
        return f"[{self.extra['section']}] {msg}", kwargs

class DynamicProxy:
    def __init__(self, domain: str, local_port: int, protocol: str = 'tcp',
                 check_interval: int = 10, udp_buffer_size: int = 4096,
                 dns_timeout: int = 5, stability_threshold: int = 3,
                 dns_servers: Optional[List[str]] = None,
                 logger: Optional[logging.Logger] = None,
                 section: str = "main",
                 tcp_idle_timeout: int = 0,
                 connect_timeout: float = 10.0):
        """
        初始化 DynamicProxy 实例

        :param domain: 要解析的域名
        :param local_port: 本地监听端口
        :param protocol: 代理协议 ('tcp' 或 'udp')
        :param check_interval: TXT记录定期检查间隔（秒）
        :param udp_buffer_size: UDP缓冲区大小
        :param dns_timeout: DNS解析超时时间（秒）
        :param stability_threshold: 地址稳定判断次数
        :param dns_servers: DNS服务器IP列表
        :param logger: 日志记录器
        :param section: 配置节名称
        :param tcp_idle_timeout: TCP 连接空闲多少秒后断开（0 表示不断开）
        :param connect_timeout: 连接目标地址的超时时间（秒）
        """
        self.domain = domain
        self.local_port = local_port
        self.protocol = protocol.lower()
        # 修复：interval 允许配成 0，会导致 while 循环空转、疯狂请求 DNS
        self.check_interval = max(1, check_interval)
        self.udp_buffer_size = udp_buffer_size
        self.target: Optional[SocketAddress] = None
        self.running = False
        self.server_socket: Optional[socket.socket] = None
        self.is_windows = os.name == 'nt'
        self.udp_target_socket: Optional[socket.socket] = None
        # 每个 UDP 客户端独享一个目标 socket，否则回包无法区分是给哪个客户端的
        self.client_sockets: Dict[SocketAddress, socket.socket] = {}
        self.client_last_active: UDPClientMap = {}
        self._udp_lock = threading.Lock()
        self.dns_timeout = dns_timeout
        self.stability_threshold = max(1, stability_threshold)
        self.logger = logger or logging.getLogger(__name__)
        self.section = section
        self.tcp_idle_timeout = max(0, tcp_idle_timeout)
        self.connect_timeout = connect_timeout

        self.resolver = dns.resolver.Resolver()
        self.resolver.timeout = self.dns_timeout
        self.resolver.lifetime = self.dns_timeout
        if dns_servers:
            self.resolver.nameservers = dns_servers
        else:
            self.resolver.nameservers = ['8.8.8.8', '8.8.4.4']

        self.recent_resolutions: deque[SocketAddress] = deque(
            maxlen=self.stability_threshold
        )
        try:
            self.resolver.cache = None
        except AttributeError:
            pass

    def resolve_txt(self) -> Optional[SocketAddress]:
        """
        解析域名的TXT记录，提取目标IP和端口

        :return: 解析成功返回 (IP, 端口) 元组，失败返回 None
        """
        try:
            answers = self.resolver.resolve(self.domain, 'TXT', lifetime=self.dns_timeout)
            for ans in answers:
                endpoint = parse_txt_endpoint(_txt_to_text(ans))
                if endpoint:
                    return endpoint
            self.logger.warning(f"{self.domain} TXT记录格式不正确")
            return None
        except dns.resolver.NXDOMAIN:
            self.logger.warning(f"{self.domain} 域名不存在")
            return None
        except dns.resolver.Timeout:
            self.logger.warning(f"{self.domain} 解析超时")
            return None
        except dns.resolver.NoAnswer:
            self.logger.warning(f"{self.domain} 没有 TXT 记录")
            return None
        except dns.resolver.NoNameservers:
            self.logger.warning(f"{self.domain} 没有可用的 DNS 服务器")
            return None
        except Exception as e:
            self.logger.warning(f"{self.domain} TXT记录解析失败: {str(e)}")
            return None

    def check_update(self, is_initial_check: bool = False) -> None:
        """
        检查并更新目标地址

        :param is_initial_check: 是否为初始检查
        """
        if is_initial_check:
            self.logger.info(f"启动时检查 {self.domain} TXT记录...")
        new_target = self.resolve_txt()

        if new_target:
            self.recent_resolutions.append(new_target)
            if is_initial_check:
                self._update_target_if_needed(new_target, is_initial_check)
                return
            if self.stability_threshold == 1:
                self._update_target_if_needed(new_target)
                return
            if len(self.recent_resolutions) == self.stability_threshold:
                if all(addr == new_target for addr in self.recent_resolutions):
                    self._update_target_if_needed(new_target)
        else:
            self.recent_resolutions.clear()

    def _update_target_if_needed(self, new_target: SocketAddress, is_initial_check: bool = False) -> None:
        """
        检查并更新目标地址

        :param is_initial_check: 是否为初始检查
        """
        if new_target != self.target:
            old_target = self.target
            self.target = new_target
            if is_initial_check:
                self.logger.info(f"{self.domain} 初始目标: {self.target[0]}:{self.target[1]}")
            else:
                self.logger.info(f"{self.domain} 目标更新: {old_target} -> {self.target[0]}:{self.target[1]}")
            self._recreate_udp_socket()

    def _recreate_udp_socket(self) -> None:
        """重新创建UDP目标套接字"""
        if self.udp_target_socket and self.protocol == 'udp':
            try:
                self.udp_target_socket.close()
            except:
                pass
            time.sleep(0.1)
            self.udp_target_socket = self.create_udp_socket()
            self.logger.info("已重建UDP目标socket")

    def create_udp_socket(self) -> socket.socket:
        """
        创建UDP套接字

        :return: 创建的UDP套接字
        """
        family = socket.AF_INET6 if self.target and ':' in self.target[0] else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        if self.is_windows:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            try:
                sock.bind(('::' if family == socket.AF_INET6 else '0.0.0.0', 0))
            except:
                pass
        sock.settimeout(1.0)
        return sock

    def tcp_proxy_handler(self, client_socket: socket.socket) -> None:
        """
        处理TCP代理连接

        :param client_socket: 客户端套接字
        """
        if not self.target:
            client_socket.close()
            return
        target_socket: Optional[socket.socket] = None
        try:
            family = socket.AF_INET6 if ':' in self.target[0] else socket.AF_INET
            target_socket = socket.socket(family, socket.SOCK_STREAM)
            # 修复：原来没有超时，目标不可达时线程会永久卡在 connect 上
            target_socket.settimeout(self.connect_timeout)
            target_socket.connect(self.target)
            target_socket.settimeout(None)
            sockets = [client_socket, target_socket]
            while True:
                # 修复：原来 select 超时 5 秒无数据就 break，
                # 导致「空闲 5 秒以上的长连接」（如 SSH、WireGuard-TCP、数据库连接池）被无端断开。
                # 现在只有显式配置了 tcp_idle_timeout 才会因空闲断开。
                timeout = self.tcp_idle_timeout if self.tcp_idle_timeout > 0 else None
                readable, _, _ = select.select(sockets, [], [], timeout)
                if not readable:
                    if self.tcp_idle_timeout > 0:
                        break
                    continue
                for sock in readable:
                    data = sock.recv(4096)
                    if not data:
                        return
                    other_sock = target_socket if sock is client_socket else client_socket
                    other_sock.sendall(data)
        except Exception as e:
            self.logger.error(f"{self.domain} TCP代理错误: {str(e)}")
        finally:
            for sock in (client_socket, target_socket):
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def udp_client_listener(self) -> None:
        """监听UDP客户端数据包"""
        while self.running:
            if not self.target or not self.server_socket:
                time.sleep(1)
                continue
            try:
                ready_to_read, _, _ = select.select([self.server_socket], [], [], 1)
                if not ready_to_read:
                    continue
                data, client_addr = self.server_socket.recvfrom(self.udp_buffer_size)
                if not data:
                    continue
                self._udp_forward(data, client_addr)
            except socket.timeout:
                continue
            except OSError as e:
                # 关闭 socket 时 select/recvfrom 会抛 OSError，属于正常退出路径
                if self.running:
                    self.logger.error(f"{self.domain} UDP客户端监听错误: {str(e)}")
                time.sleep(0.2)
            except Exception as e:
                self.logger.error(f"{self.domain} UDP客户端监听错误: {str(e)}")

    def _udp_forward(self, data: bytes, client_addr: SocketAddress) -> None:
        """把客户端数据发给目标地址。

        修复：原实现所有客户端共用同一个 udp_target_socket，
        回包时用 _find_recent_client() 猜一个客户端，多客户端并发时会串包
        （例如两个 WireGuard/QUIC 客户端同时在线，回包可能发给错误的人）。
        现在每个客户端独占一个已 connect 到目标的 socket，回包天然对应。
        """
        target = self.target
        if not target:
            return
        with self._udp_lock:
            sock = self.client_sockets.get(client_addr)
            need_new = sock is None
            if need_new:
                try:
                    sock = self.create_udp_socket()
                    sock.connect(target)
                except Exception as e:
                    self.logger.error(f"{self.domain} 创建UDP目标socket失败: {str(e)}")
                    if sock:
                        try:
                            sock.close()
                        except Exception:
                            pass
                    return
                self.client_sockets[client_addr] = sock
                threading.Thread(
                    target=self._udp_reply_listener,
                    args=(client_addr, sock),
                    daemon=True
                ).start()
            self.client_last_active[client_addr] = time.time()

        try:
            sock.send(data)
        except OSError as e:
            self.logger.error(f"{self.domain} UDP转发失败: {str(e)}")
            self._drop_client(client_addr)

    def _udp_reply_listener(self, client_addr: SocketAddress, sock: socket.socket) -> None:
        """接收目标返回的UDP数据并回送给对应客户端"""
        while self.running:
            with self._udp_lock:
                if self.client_sockets.get(client_addr) is not sock:
                    return
            try:
                data = sock.recv(self.udp_buffer_size)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data:
                continue
            with self._udp_lock:
                self.client_last_active[client_addr] = time.time()
            try:
                if self.server_socket:
                    self.server_socket.sendto(data, client_addr)
            except OSError as e:
                self.logger.error(f"{self.domain} UDP回包失败: {str(e)}")
                return

    def _drop_client(self, client_addr: SocketAddress) -> None:
        """关闭并移除某个客户端的UDP socket"""
        with self._udp_lock:
            sock = self.client_sockets.pop(client_addr, None)
            self.client_last_active.pop(client_addr, None)
        if sock:
            try:
                sock.close()
            except Exception:
                pass

    def udp_proxy_handler(self) -> None:
        """启动UDP代理"""
        threading.Thread(target=self.udp_client_listener, daemon=True).start()
        self._cleanup_expired_clients()

    def _cleanup_expired_clients(self) -> None:
        """清理过期的客户端记录"""
        while self.running:
            current_time = time.time()
            with self._udp_lock:
                expired = [
                    addr for addr, last in self.client_last_active.items()
                    if current_time - last > 60
                ]
            for addr in expired:
                self._drop_client(addr)
            time.sleep(5)

    def start_server(self) -> None:
        """启动服务"""
        try:
            socket_type = socket.SOCK_STREAM if self.protocol == 'tcp' else socket.SOCK_DGRAM
            self.server_socket = socket.socket(socket.AF_INET, socket_type)
            self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if self.is_windows and self.protocol == 'udp':
                self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self.server_socket.bind(('0.0.0.0', self.local_port))
            self.logger.info(f"{self.domain} {self.protocol.upper()}代理已启动，监听端口 {self.local_port}")
            if self.protocol == 'tcp':
                self._start_tcp_server()
            else:
                self.udp_proxy_handler()
        except Exception as e:
            self.logger.error(f"{self.domain} 服务器启动错误: {str(e)}")
            self.running = False

    def _start_tcp_server(self) -> None:
        """启动TCP服务器"""
        if not self.server_socket:
            return
        self.server_socket.listen(128)
        while self.running:
            try:
                self.server_socket.settimeout(1)
                client_socket, _ = self.server_socket.accept()
                threading.Thread(
                    target=self.tcp_proxy_handler,
                    args=(client_socket,),
                    daemon=True
                ).start()
            except socket.timeout:
                continue
            except OSError:
                # 停止时 close() 会让 accept 抛 OSError，不该当成错误刷屏
                if not self.running:
                    break
                time.sleep(0.2)
            except Exception as e:
                self.logger.error(f"{self.domain} 接受连接失败: {str(e)}")
                time.sleep(0.2)

    def start(self) -> None:
        """启动TCP服务器"""
        self.running = True
        self.check_update(is_initial_check=True)
        threading.Thread(target=self.start_server, daemon=True).start()
        try:
            while self.running:
                time.sleep(self.check_interval)
                self.check_update()
        except KeyboardInterrupt:
            self.logger.info(f"{self.domain} 用户中断，正在退出...")
        finally:
            self.running = False
            self.stop()

    def stop(self) -> None:
        """停止代理并释放所有 socket"""
        self.running = False
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass
            self.server_socket = None
        if self.udp_target_socket:
            try:
                self.udp_target_socket.close()
            except Exception:
                pass
            self.udp_target_socket = None
        with self._udp_lock:
            socks = list(self.client_sockets.values())
            self.client_sockets.clear()
            self.client_last_active.clear()
        for sock in socks:
            try:
                sock.close()
            except Exception:
                pass


def load_config_and_start(config_file: str):
    """
    加载配置文件并启动代理服务

    :param config_file: 配置文件路径
    """
    config = configparser.ConfigParser()
    # 修复：配置文件不存在时 config.sections() 为空，程序会「静默空转」
    if not os.path.exists(config_file):
        logging.error(f"配置文件不存在: {config_file}")
        sys.exit(1)
    config.read(config_file, encoding="utf-8")

    log_file = None
    if config.has_section("global") and config.has_option("global", "log_file"):
        log_file = config.get("global", "log_file").strip()
    log_path = get_log_path(log_file)
    setup_logging(log_path)

    proxies = []
    for section in config.sections():
        if section == "global":
            continue
        # 修复：某个 section 少写 domain / 端口写成非法值时，原来会直接抛异常
        # 把整个进程带崩（其他本来正常的代理也一起挂掉）
        try:
            domain = config.get(section, "domain")
            local_port = config.getint(section, "local_port")
            protocol = config.get(section, "protocol", fallback="tcp")
            interval = config.getint(section, "interval", fallback=10)
            stability = config.getint(section, "stability", fallback=3)
            dns_servers = config.get(section, "dns_servers", fallback="")
            dns_servers_list = dns_servers.split() if dns_servers else None
        except Exception as e:
            logging.error(f"配置节 [{section}] 无效，已跳过: {e}")
            continue

        section_logger = SectionLoggerAdapter(logging.getLogger(__name__), {"section": section})

        proxy = DynamicProxy(domain, local_port, protocol, interval,
                             stability_threshold=stability,
                             dns_servers=dns_servers_list,
                             logger=section_logger,
                             section=section)
        proxies.append(proxy)
        threading.Thread(target=proxy.start, daemon=True).start()

    if not proxies:
        logging.error("配置文件中没有任何有效的代理配置")
        sys.exit(1)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logging.info("检测到 Ctrl+C，正在停止所有代理...")
        for p in proxies:
            p.stop()
        time.sleep(1)

if __name__ == "__main__":

    parser = argparse.ArgumentParser(description='dns-txt-proxy 稳定版动态域名代理程序')
    parser.add_argument('--domain', help='要解析的域名')
    parser.add_argument('--local-port', type=int, help='本地监听端口')
    parser.add_argument('--protocol', choices=['tcp', 'udp'], default='tcp', help='代理协议')
    parser.add_argument('--interval', type=int, default=10, help='TXT记录定期检查间隔（秒）')
    parser.add_argument('--stability', type=int, default=3, help='地址稳定判断次数（默认3次）')
    parser.add_argument('--dns-servers', nargs='*', help='DNS服务器IP列表')
    parser.add_argument('--config', help='配置文件路径（未指定domain时使用）', default="config.conf")
    parser.add_argument('--log-file', help='日志文件路径（可选）')
    parser.add_argument('--tcp-idle-timeout', type=int, default=0,
                        help='TCP连接空闲多少秒后断开（0=不断开，默认0）')

    args = parser.parse_args()

    if args.domain and args.local_port:
        log_path = get_log_path(args.log_file)
        setup_logging(log_path)
        proxy = DynamicProxy(
            domain=args.domain,
            local_port=args.local_port,
            protocol=args.protocol,
            check_interval=args.interval,
            stability_threshold=args.stability,
            dns_servers=args.dns_servers,
            tcp_idle_timeout=args.tcp_idle_timeout
        )
        proxy.start()
    else:
        if not os.path.exists(args.config):
            logging.error(f"未提供参数且找不到配置文件 {args.config}")
            sys.exit(1)
        load_config_and_start(args.config)

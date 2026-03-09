import socket
import time
import asyncio
import logging
from pykonkeio.utils import encrypt, decrypt,logger

PORT = 27431
KEY = b'fdsl;mewrjope456fds4fbvfnjwaugfo'
# 设备硬件类型映射表
DEVICE_HW_TYPE_MAP = {
    'hv1.0.4': 'mini_w',
    'hv1.0.5': 'k2',
    'hv2.0.1': 'k2pro'
}

class AsyncKonkeSearcher:
    def __init__(self):
        self._sock = None
        self.found_ips = set()  # 用于存储找到的IP地址，使用set避免重复
        self._stop_event = asyncio.Event()
        self._log = logger()

        self._original_log_level = self._log.level
        
    def _print_device_info(self, ip, mac, password, action, device_type):
        parts = action.split("#", 2)  # 最多拆成 3 部分

        # 给默认值，避免索引越界
        status = parts[0] if len(parts) > 0 else ""
        hw_version = parts[1] if len(parts) > 1 else "unknown"
        sw_version  = parts[2] if len(parts) > 2 else "unknown"
        model = DEVICE_HW_TYPE_MAP.get(hw_version, 'unknown')

        self._log.debug(f"发现设备 IP: {ip}")
        self._log.debug(f"  MAC地址: '{mac}'")
        self._log.debug(f"  硬件版本: '{hw_version}'")
        self._log.debug(f"  软件版本: '{sw_version}'")
        self._log.debug(f"  设备密码: '{password}'")
        self._log.debug(f"  设备状态: '{status}'")
        self._log.debug(f"  设备类型: '{model}'\n")
    
    async def _get_socket(self):
        """获取或创建异步UDP套接字"""
        if self._sock is None:
            # 创建非阻塞套接字
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setblocking(False)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(('', PORT))
        return self._sock

    async def _send(self, ip, mac, password, param1, param2):
        """异步发送搜索包"""
        sock = await self._get_socket()
        address = (ip, PORT)
        cmd = f'lan_phone%{mac}%{password}%{param1}%{param2}'
        encrypted_cmd = encrypt(cmd)
        
        # 使用loop.sock_sendto实现异步发送
        loop = asyncio.get_event_loop()
        await loop.sock_sendto(sock, encrypted_cmd, address)

    async def _receive(self, timeout=5):
        """异步接收响应"""
        sock = await self._get_socket()
        loop = asyncio.get_event_loop()
        
        try:
            # 使用带超时的异步接收
            data, address = await asyncio.wait_for(
                loop.sock_recvfrom(sock, 128),
                timeout=timeout
            )
        except asyncio.TimeoutError:
            return None
            
        decrypted_data = decrypt(data)
        
        # 排除自己发出的包
        if decrypted_data.startswith("lan_phone%mac%nopassword%"):
            return None
            
        # 解析响应
        try:
            parts = decrypted_data.split('%')
            if len(parts) >= 5:
                _, mac, password, action, device_type = parts[:5]
                ip, port = address
                return ip, mac, password, action, device_type
            return None
        except Exception:
            return None

    async def _receive_loop(self, timeout):
        """接收响应的循环"""
        start_time = time.time()
        
        while not self._stop_event.is_set() and time.time() - start_time < timeout:
            result = await self._receive(timeout=1)  # 每次接收超时1秒
            
            if result is None:
                continue
                
            ip, _, _, _, device_type = result
            
            # 只添加符合条件的设备IP
            if device_type == 'hack' and ip not in self.found_ips:
                self.found_ips.add(ip)
                self._print_device_info(*result)

    async def search(self, ips=['255.255.255.255'], retry=3, timeout=10):
        """
        异步搜索Konke设备并返回找到的IP地址列表
        
        :param ips: 广播IP地址列表
        :param retry: 发送重试次数
        :param timeout: 接收超时时间(秒)
        :return: 找到的IP地址列表
        """
        self.found_ips.clear()
        self._stop_event.clear()
        self._log.setLevel(logging.DEBUG)
        
        try:
            # 获取当前时间作为参数
            datetime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            
            # 启动接收循环任务
            receive_task = asyncio.create_task(self._receive_loop(timeout))
            
            # 多次发送搜索包
            for attempt in range(retry):
                for ip in ips:
                    await self._send(ip, 'mac', 'nopassword', datetime, 'heart')
                
                # 最后一次尝试后不等待
                if attempt < retry - 1:
                    await asyncio.sleep(1)
            
            # 等待接收循环完成
            await receive_task
            self._log.debug(f"搜索完成，共发现 {len(self.found_ips)} 个设备")
            
        finally:
            # 清理资源
            if self._sock:
                self._sock.close()
                self._sock = None
            self._stop_event.set()
            self._log.setLevel(self._original_log_level)
            
        # 返回找到的IP列表
        return list(self.found_ips)
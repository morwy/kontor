#!/usr/bin/env python

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import logging
import os
import pathlib
import shutil
import socket
import ssl
import threading
import time
from importlib.metadata import version
from logging.handlers import TimedRotatingFileHandler

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dacite import Config, from_dict

from kontor.clerk import Clerk
from kontor.exceptions import (MissingWorkingDirectoryException,
                               ProcedureAlreadyPresentException,
                               ServerCertificateKeyMissingException,
                               ServerCertificateMissingException,
                               ServerStartTimeoutException)
from kontor.structures import (ApplicantDossier, BureauOperationProtocol,
                               ProcedureProtocol)


class Bureau:
    def __init__(self, working_folder_path: str):
        self.__socket: socket.socket | None = None
        self.__ssl_context = None
        self.__configuration: BureauOperationProtocol = BureauOperationProtocol()
        self.__is_server_started = False
        self.__is_bureau_shutting_down = False

        self.__server_thread: threading.Thread | None = None
        self.__client_threads: list[threading.Thread] = []
        self.__clerks: list[Clerk] = []

        self.__scheduler: BackgroundScheduler | None = None
        self.__temp_directory_lock = threading.Lock()
        self.__active_temp_folders: set[str] = set()

        self.__working_directory = str(working_folder_path)
        pathlib.Path(self.__working_directory).mkdir(parents=True, exist_ok=True)

        self.__temp_directory = os.path.join(self.__working_directory, "temp")
        pathlib.Path(self.__temp_directory).mkdir(parents=True, exist_ok=True)

        #
        # Enable daily logging both to file and stdout.
        #
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s:%(levelname)s %(message)s")
        )

        log_directory = os.path.join(self.__working_directory, "logs")
        pathlib.Path(log_directory).mkdir(parents=True, exist_ok=True)

        filename = "bureau.log"
        filepath = os.path.join(log_directory, filename)

        file_handler = TimedRotatingFileHandler(
            filepath, when="midnight", backupCount=60
        )
        file_handler.suffix = "%Y%m%d"
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s:%(levelname)s %(message)s")
        )

        self.__logger = logging.getLogger(__name__)
        self.__logger.setLevel(logging.DEBUG)
        self.__logger.addHandler(stream_handler)
        self.__logger.addHandler(file_handler)

        try:
            kontor_version = version("kontor")
            self.__logger.info(
                "Initializing the kontor bureau of version %s.", kontor_version
            )
        except Exception as _:  # pylint: disable=broad-except
            self.__logger.warning("Kontor bureau version was not found.")

        self.__parse_configuration_json_file()

        #
        # Try loading SSL certificate.
        #
        is_certificate_loaded = False
        certificate_path = self.__configuration.certificate_path
        if certificate_path:
            if os.path.exists(certificate_path):
                is_certificate_loaded = True
            else:
                certificate_path = os.path.join(
                    self.__working_directory, self.__configuration.certificate_path
                )
                is_certificate_loaded = os.path.exists(certificate_path)

        if self.__configuration.forced_ssl_usage and not is_certificate_loaded:
            self.__logger.critical("Server certificate file is missing!")
            raise ServerCertificateMissingException(
                "Server certificate file is missing!"
            )

        is_certificate_key_loaded = False
        certificate_key_path = self.__configuration.certificate_key_path
        if certificate_key_path:
            if os.path.exists(certificate_key_path):
                is_certificate_key_loaded = True
            else:
                certificate_key_path = os.path.join(
                    self.__working_directory, self.__configuration.certificate_key_path
                )
                is_certificate_key_loaded = os.path.exists(certificate_key_path)

        if self.__configuration.forced_ssl_usage and not is_certificate_key_loaded:
            self.__logger.critical("Server certificate key file is missing!")
            raise ServerCertificateKeyMissingException(
                "Server certificate key file is missing!"
            )

        if is_certificate_loaded and is_certificate_key_loaded:
            self.__ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            self.__ssl_context.load_cert_chain(
                certfile=certificate_path, keyfile=certificate_key_path
            )

            self.__logger.info(
                "SSL certificate '%s' and its key '%s' were loaded successfully.",
                certificate_path,
                certificate_key_path,
            )
        else:
            self.__logger.info("No SSL certificate was loaded.")

    def __parse_configuration_json_file(self, configuration_filepath=None):
        """
        Try to locate configuration file in the working directory.
        """
        if configuration_filepath is None:
            configuration_filepath = os.path.join(
                self.__working_directory, "server_configuration.json"
            )

        #
        # Use default settings if no file was found. Create file with default settings.
        #
        if not os.path.exists(configuration_filepath):
            self.__save_configuration_to_json_file()
            return

        #
        # Read configuration JSON.
        #
        with open(configuration_filepath, "r", encoding="utf-8") as json_file:
            configuration_json = json.load(json_file)

        self.__configuration = from_dict(
            data_class=BureauOperationProtocol,
            data=configuration_json,
            config=Config(check_types=False),
        )

    def __save_configuration_to_json_file(self, configuration_filepath=None):
        if configuration_filepath is None:
            configuration_filepath = os.path.join(
                self.__working_directory, "server_configuration.json"
            )

        with open(configuration_filepath, "w", encoding="utf-8") as file:
            json.dump(
                dataclasses.asdict(self.__configuration),
                file,
                ensure_ascii=False,
                indent=4,
            )

    def __is_user_auth_correct(self, username: str, password_hash: str) -> bool:
        """
        Reading and parsing file every time function is called for loading file changes.
        Should be fine with small user databases.
        """
        user_db_filepath = os.path.join(self.__working_directory, "server_users.json")
        with open(user_db_filepath, "r", encoding="utf-8") as json_file:
            user_db_json = json.load(json_file)

        for user in user_db_json:
            if username == user["username"]:
                if password_hash == user["password_hash"]:
                    return True

        return False

    def __is_procedure_allowed_for_user(self, username: str, procedure: str) -> bool:
        """
        Reading and parsing file every time function is called for loading file changes.
        Should be fine with small user databases.
        """
        user_db_filepath = os.path.join(self.__working_directory, "server_users.json")
        with open(user_db_filepath, "r", encoding="utf-8") as json_file:
            user_db_json = json.load(json_file)

        for user in user_db_json:
            if username == user["username"]:
                if procedure in user["allowed_procedures"]:
                    return True

        return False

    def __register_temp_folder(self, folder_path: str):
        """
        Registers a temporary folder as actively in use so that it is not removed
        by the periodic cleanup while a clerk is still serving an applicant.
        """
        with self.__temp_directory_lock:
            self.__active_temp_folders.add(folder_path)

    def __unregister_temp_folder(self, folder_path: str):
        """
        Unregisters a temporary folder once a clerk has finished serving an applicant,
        making it eligible for the periodic cleanup.
        """
        with self.__temp_directory_lock:
            self.__active_temp_folders.discard(folder_path)

    @staticmethod
    def __get_directory_size_bytes(directory_path: str) -> int:
        total_size = 0
        for dirpath, _, filenames in os.walk(directory_path):
            for filename in filenames:
                file_path = os.path.join(dirpath, filename)
                if not os.path.islink(file_path):
                    total_size += os.path.getsize(file_path)

        return total_size

    @staticmethod
    def __format_size(size_bytes: int) -> str:
        size = float(size_bytes)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024 or unit == "TB":
                return f"{size:.2f} {unit} ({size_bytes} bytes)"
            size /= 1024

        return f"{size_bytes} bytes"

    def __cleanup_temp_directory(self):
        """
        Periodically removes orphaned temporary folders that were left behind by
        procedures which terminated abnormally. A folder is removed only if it is not
        currently in use by a clerk and it is older than the maximum storage period.
        The folder age is derived from the timestamp prefix of the folder name
        (format %Y%m%d_%H%M%S). Access to the temporary directory is guarded by a
        mutex to safely handle parallel access from serving clerks.
        """
        self.__logger.info("Starting temporary directory cleanup.")

        removed_folders: list[str] = []
        freed_bytes = 0

        with self.__temp_directory_lock:
            if not os.path.exists(self.__temp_directory):
                self.__logger.info(
                    "Temporary directory %s does not exist, nothing to clean up.",
                    self.__temp_directory,
                )
                return

            now = datetime.datetime.now()

            for folder_name in os.listdir(self.__temp_directory):
                folder_path = os.path.join(self.__temp_directory, folder_name)

                if not os.path.isdir(folder_path):
                    continue

                if folder_path in self.__active_temp_folders:
                    self.__logger.debug(
                        "Skipping temporary folder %s, it is currently in use.",
                        folder_path,
                    )
                    continue

                timestamp_prefix = "_".join(folder_name.split("_")[:2])
                try:
                    folder_timestamp = datetime.datetime.strptime(
                        timestamp_prefix, "%Y%m%d_%H%M%S"
                    )
                except ValueError:
                    self.__logger.debug(
                        "Skipping temporary folder %s, its name does not contain a valid timestamp.",
                        folder_path,
                    )
                    continue

                folder_age_hours = (now - folder_timestamp).total_seconds() / 3600
                if folder_age_hours < self.__configuration.max_storage_period_hours:
                    self.__logger.debug(
                        "Skipping temporary folder %s, it is not old enough (%.2f of %d hours).",
                        folder_path,
                        folder_age_hours,
                        self.__configuration.max_storage_period_hours,
                    )
                    continue

                try:
                    folder_size_bytes = self.__get_directory_size_bytes(folder_path)
                    shutil.rmtree(folder_path)
                    removed_folders.append(folder_path)
                    freed_bytes += folder_size_bytes
                    self.__logger.debug(
                        "Removed orphaned temporary folder %s, freed %s.",
                        folder_path,
                        self.__format_size(folder_size_bytes),
                    )
                except Exception as exception:  # pylint: disable=broad-except
                    self.__logger.warning(
                        "Failed to remove temporary folder %s during cleanup (%s).",
                        folder_path,
                        str(exception),
                    )

        self.__logger.info(
            "Temporary directory cleanup finished. Removed %d folder(s), freed %s.",
            len(removed_folders),
            self.__format_size(freed_bytes),
        )

    def __start_temp_cleanup_scheduler(self):
        """
        Starts the background scheduler responsible for the periodic cleanup of
        orphaned temporary folders. The schedule is defined by a cron expression
        in the server configuration.
        """
        if not self.__configuration.temp_cleanup_enabled:
            self.__logger.info(
                "Periodic temporary directory cleanup is disabled in configuration."
            )
            return

        try:
            trigger = CronTrigger.from_crontab(self.__configuration.temp_cleanup_cron)
        except ValueError as exception:
            self.__logger.error(
                "Failed to schedule temporary directory cleanup, invalid cron expression '%s' (%s).",
                self.__configuration.temp_cleanup_cron,
                str(exception),
            )
            return

        self.__scheduler = BackgroundScheduler()
        self.__scheduler.add_job(
            self.__cleanup_temp_directory,
            trigger=trigger,
            id="temp_directory_cleanup",
        )
        self.__scheduler.start()

        self.__logger.info(
            "Scheduled periodic temporary directory cleanup with cron expression '%s'.",
            self.__configuration.temp_cleanup_cron,
        )

    def __service_applicant_in_new_cubicle(self, clerk: Clerk, address):
        clerk.provide_service()

        #
        # Automatically remove itself from list of client threads.
        #
        self.__clerks.remove(clerk)
        self.__client_threads.remove(threading.current_thread())

        self.__logger.info("%s: Thread for connection was closed.", address)

    def add_user(self, username: str, password: str, allowed_procedures: list):
        if not os.path.exists(self.__working_directory):
            raise MissingWorkingDirectoryException(
                "Working directory is not set, aborting start."
            )

        if not os.path.exists(self.__temp_directory):
            raise MissingWorkingDirectoryException(
                "Temporary directory is not set, aborting start."
            )

        new_user = ApplicantDossier()
        new_user.username = username
        new_user.password_hash = hashlib.sha512(password.encode("utf-8")).hexdigest()
        new_user.allowed_procedures = allowed_procedures

        user_db_json = []
        user_db_filepath = os.path.join(self.__working_directory, "server_users.json")
        if os.path.exists(user_db_filepath):
            with open(user_db_filepath, "r", encoding="utf-8") as json_file:
                user_db_json = json.load(json_file)

        user_db_json.append(dataclasses.asdict(new_user))

        with open(user_db_filepath, "w", encoding="utf-8") as file:
            json.dump(
                user_db_json,
                file,
                ensure_ascii=False,
                indent=4,
            )

    def add_procedure(self, name: str, operation: str, overwrite: bool = False):
        if not os.path.exists(self.__working_directory):
            raise MissingWorkingDirectoryException(
                "Working directory is not set, aborting start."
            )

        if not os.path.exists(self.__temp_directory):
            raise MissingWorkingDirectoryException(
                "Temporary directory is not set, aborting start."
            )

        if not overwrite and name in self.__configuration.procedures:
            raise ProcedureAlreadyPresentException(
                f"Procedure {name} is already present in configuration."
            )

        procedure = ProcedureProtocol()
        procedure.name = name
        procedure.operation = operation
        procedure.error_codes = [1]

        self.__configuration.procedures[name] = procedure
        self.__save_configuration_to_json_file()

    def start_async(self):
        self.__server_thread = threading.Thread(target=self.start, daemon=True)
        self.__server_thread.start()

        max_seconds_to_wait = 30
        timeout = time.time() + max_seconds_to_wait
        while not self.__is_server_started:
            time.sleep(1)

            if time.time() >= timeout:
                raise ServerStartTimeoutException(
                    f"Failed to start server in {max_seconds_to_wait} seconds!"
                )

    def start(self):
        if not os.path.exists(self.__working_directory):
            self.__logger.critical("Working directory is not set, aborting start.")
            raise MissingWorkingDirectoryException(
                "Working directory is not set, aborting start."
            )

        if not os.path.exists(self.__temp_directory):
            self.__logger.critical("Temporary directory is not set, aborting start.")
            raise MissingWorkingDirectoryException(
                "Temporary directory is not set, aborting start."
            )

        self.__logger.info(
            "Opening bureau's reception at %s:%d.",
            self.__configuration.ip_address,
            self.__configuration.port,
        )

        self.__socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.__socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.__socket.bind((self.__configuration.ip_address, self.__configuration.port))
        self.__socket.listen(self.__configuration.max_parallel_connections)
        self.__socket.settimeout(0.5)

        self.__logger.info("Starting to listen for incoming connections.")

        self.__start_temp_cleanup_scheduler()

        self.__is_server_started = True
        while not self.__is_bureau_shutting_down:
            try:
                client_socket, address = self.__socket.accept()

                self.__logger.info("New incoming connection from %s.", address)

                client_socket.settimeout(
                    self.__configuration.client_idle_timeout_seconds
                )
                selected_client_socket = client_socket

                if self.__ssl_context is not None:
                    selected_client_socket = self.__ssl_context.wrap_socket(
                        client_socket,
                        server_side=True,
                    )

                clerk = Clerk(
                    self.__configuration,
                    self.__temp_directory,
                    self.__logger,
                    selected_client_socket,
                    address,
                    self.__is_user_auth_correct,
                    self.__is_procedure_allowed_for_user,
                    self.__register_temp_folder,
                    self.__unregister_temp_folder,
                )

                thread = threading.Thread(
                    target=self.__service_applicant_in_new_cubicle,
                    args=(
                        clerk,
                        address,
                    ),
                )
                thread.start()

                self.__clerks.append(clerk)
                self.__client_threads.append(thread)

            except socket.timeout:
                #
                # Ignore socket.timeout exception.
                #
                time.sleep(0.5)

            except Exception as exception:  # pylint: disable=broad-except
                self.__logger.info(
                    "Caught exception during waiting for new connections. Exception %s.",
                    str(exception),
                )
                time.sleep(0.5)

    def shutdown(self):
        """
        Gracefully shuts down the bureau, waiting for clerks to complete their job.
        Max wait is defined by bureau protocol.
        """
        self.__logger.info("Shutting down the bureau.")

        self.__is_bureau_shutting_down = True

        if self.__scheduler is not None:
            self.__logger.info("Stopping periodic temporary directory cleanup.")
            self.__scheduler.shutdown(wait=False)
            self.__scheduler = None

        for clerk in self.__clerks:
            clerk.notify_about_shutdown()

        grace_shutdown_start_time = time.process_time()
        while (
            len(self.__client_threads) > 0
            and (time.process_time() - grace_shutdown_start_time)
            >= self.__configuration.max_grace_shutdown_timeout_seconds
        ):
            self.__logger.info(
                "Waiting for %d thread to complete their jobs (max wait %d seconds).",
                len(self.__client_threads),
                self.__configuration.max_grace_shutdown_timeout_seconds,
            )
            time.sleep(5)

        #
        # Somewhat weird way of stopping endlessly waiting socket.accept.
        # TODO: is it still needed?
        #
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(
            (self.__configuration.ip_address, self.__configuration.port)
        )
        if self.__socket is not None:
            self.__socket.close()

        if self.__server_thread is not None:
            self.__logger.info(
                "Server is running in async mode, waiting for thread to finish."
            )
            self.__server_thread.join()

        self.__logger.info("Shutdown complete.")

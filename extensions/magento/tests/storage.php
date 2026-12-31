<?php
declare(strict_types=1);

/** MagentoOrderCopyStorage's transaction, on a stand-in for Magento's connection. Required by run.php. */

namespace Magento\Framework\DB\Adapter {
    interface AdapterInterface {}
}

namespace Magento\Framework\App {
    final class ResourceConnection
    {
        /** @var list<string> */
        public array $statements = [];

        public function getConnection(): \Magento\Framework\DB\Adapter\AdapterInterface
        {
            return new class ($this) implements \Magento\Framework\DB\Adapter\AdapterInterface {
                public function __construct(private readonly ResourceConnection $made) {}

                public function query(string $sql): void
                {
                    $this->made->statements[] = $sql;
                }

                public function beginTransaction(): void
                {
                    $this->made->statements[] = 'begin';
                }
            };
        }
    }
}

namespace {
    require_once __DIR__ . '/../Model/MagentoOrderCopyStorage.php';

    $class = new ReflectionClass(BorderTabby\Extension\Model\MagentoOrderCopyStorage::class);
    $storage = $class->newInstanceWithoutConstructor();
    $resource = new Magento\Framework\App\ResourceConnection();
    $class->getProperty('resourceConnection')->setValue($storage, $resource);
    $storage->beginTransaction();
    check(
        $resource->statements === ['SET TRANSACTION ISOLATION LEVEL READ COMMITTED', 'begin'],
        'the stock is read as it is once the lock is held',
    );
}

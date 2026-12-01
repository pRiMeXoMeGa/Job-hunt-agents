"""Print a new random MEMORY_ENCRYPTION_KEY for your .env file."""
from app.db.crypto import FieldCipher

if __name__ == "__main__":
    print(FieldCipher.generate_key())
